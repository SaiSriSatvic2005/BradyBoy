import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/material.dart';
import 'package:web_socket_channel/web_socket_channel.dart';
import '../services/brady_api_client.dart';

class ChatMessage {
  final String sender;
  final String text;
  final bool isError;
  final List<dynamic> toolEvents;
  final int? latencyMs;
  final String? route;

  const ChatMessage({
    required this.sender,
    required this.text,
    this.isError = false,
    this.toolEvents = const [],
    this.latencyMs,
    this.route,
  });
}

class ChatScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final Map<String, dynamic>? pendingToolApproval;
  final ValueChanged<Map<String, dynamic>?> onPendingToolChanged;
  final ValueChanged<bool>? onConnectionStatusChanged;

  const ChatScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.pendingToolApproval,
    required this.onPendingToolChanged,
    this.onConnectionStatusChanged,
  });

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> {
  final TextEditingController _controller = TextEditingController();
  final ScrollController _scrollController = ScrollController();
  final List<ChatMessage> _messages = [];
  final Set<String> _seenTurnIds = {};
  bool _sending = false;
  bool _liveMicActive = false;
  bool _speakReplies = true;
  bool _wakeWordEnabled = true;
  bool _micBusy = false;
  bool _wsConnected = false;
  bool _disposed = false;
  String? _banner;
  String? _lastBriefing;
  String _voiceStatus = 'Mic Idle';
  WebSocketChannel? _ws;
  StreamSubscription? _wsSub;
  Timer? _wsReconnectTimer;

  @override
  void initState() {
    super.initState();
    _bootstrap();
  }

  @override
  void didUpdateWidget(covariant ChatScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.connectionVersion != oldWidget.connectionVersion) {
      _wsReconnectTimer?.cancel();
      _wsSub?.cancel();
      _ws?.sink.close();
      _wsConnected = false;
      _bootstrap();
    }
  }

  void _bootstrap() {
    _loadBriefing();
    _loadVoiceStatus();
    _syncPendingApproval();
    _connectEvents();
  }

  Future<void> _syncPendingApproval() async {
    try {
      final pending = await widget.client.getPendingApproval();
      if (!mounted) return;
      widget.onPendingToolChanged(pending);
    } catch (_) {}
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scrollController.hasClients) {
        _scrollController.animateTo(
          _scrollController.position.maxScrollExtent,
          duration: const Duration(milliseconds: 220),
          curve: Curves.easeOut,
        );
      }
    });
  }

  Future<void> _loadBriefing() async {
    try {
      final briefing = await widget.client.getBriefing();
      widget.onConnectionStatusChanged?.call(true);
      final clean = briefing.trim();
      if (!mounted || clean.isEmpty || clean == _lastBriefing) return;
      _lastBriefing = clean;
      setState(() {
        _messages.add(ChatMessage(sender: 'Brady', text: clean));
      });
      _scrollToBottom();
    } catch (_) {
      widget.onConnectionStatusChanged?.call(false);
    }
  }

  bool _isOfflineError(Object e) {
    final lower = e.toString().toLowerCase();
    return lower.contains('refused') ||
        lower.contains('errno = 1225') ||
        lower.contains('errno = 111') ||
        lower.contains('timed out') ||
        lower.contains('timeoutexception') ||
        lower.contains('socket');
  }

  String get _offlineStatusLabel => Platform.isAndroid
      ? 'Offline — tap ⚙ to set PC IP'
      : 'Core Offline — relaunch Brady or wait for auto-restart';

  Future<void> _loadVoiceStatus() async {
    try {
      final st = await widget.client.getVoiceStatus();
      widget.onConnectionStatusChanged?.call(true);
      if (!mounted) return;
      setState(() {
        _liveMicActive = (st['live_running'] as bool?) ?? false;
        _speakReplies = (st['speak_replies'] as bool?) ?? true;
        _wakeWordEnabled = (st['wake_word_enabled'] as bool?) ?? true;
        _voiceStatus = (st['last_status'] ?? (_liveMicActive ? 'Listening...' : 'Mic Idle')).toString();
      });
    } catch (e) {
      if (_isOfflineError(e)) {
        widget.onConnectionStatusChanged?.call(false);
        if (mounted) {
          setState(() {
            _liveMicActive = false;
            _voiceStatus = _offlineStatusLabel;
          });
        }
      }
    }
  }

  void _recordVoiceTurn({
    String? turnId,
    required String heard,
    required String reply,
    required List<dynamic> events,
    Map<String, dynamic>? approval,
    int? latencyMs,
    String? route,
  }) {
    if (turnId != null && turnId.isNotEmpty) {
      if (_seenTurnIds.contains(turnId)) return;
      if (_seenTurnIds.length > 100) {
        _seenTurnIds.clear();
      }
      _seenTurnIds.add(turnId);
    }
    widget.onPendingToolChanged(approval);
    setState(() {
      if (heard.isNotEmpty) {
        _messages.add(ChatMessage(sender: 'You (Voice)', text: heard));
      }
      if (reply.isNotEmpty) {
        _messages.add(ChatMessage(
          sender: 'Brady',
          text: reply,
          toolEvents: events,
          latencyMs: latencyMs,
          route: route,
        ));
      }
    });
    _scrollToBottom();
  }

  void _scheduleWsReconnect() {
    if (_disposed || !mounted) return;
    _wsReconnectTimer?.cancel();
    _wsReconnectTimer = Timer(const Duration(seconds: 3), () {
      if (!_disposed && mounted && !_wsConnected) {
        _connectEvents();
      }
    });
  }

  Future<void> _handleWsDisconnect() async {
    _wsConnected = false;
    widget.onConnectionStatusChanged?.call(false);
    try {
      await widget.client.checkHealth();
      if (!_disposed && mounted) {
        widget.onConnectionStatusChanged?.call(true);
      }
    } catch (_) {
      if (!_disposed && mounted) {
        setState(() {
          _liveMicActive = false;
          _voiceStatus = _offlineStatusLabel;
        });
      }
    }
    _scheduleWsReconnect();
  }

  void _connectEvents() {
    if (_disposed || !mounted) return;
    _wsReconnectTimer?.cancel();
    _wsSub?.cancel();
    try {
      _ws = widget.client.connectWebSocket();
      _wsConnected = true;
      _wsSub = _ws!.stream.listen(
        (raw) {
          try {
            final event = jsonDecode(raw.toString()) as Map<String, dynamic>;
            final type = event['type'];
            if (!mounted) return;
            _wsConnected = true;
            widget.onConnectionStatusChanged?.call(true);
            if (type == 'job_completed') {
              final job = event['job'] as Map<String, dynamic>?;
              final jobId = job?['id'] ?? event['job_id'];
              final resultText = (job?['result_text'] ?? event['result'] ?? 'Done.').toString();
              setState(() {
                _banner = 'Background Job #$jobId completed';
                _messages.add(ChatMessage(
                  sender: 'Brady (Job #$jobId)',
                  text: resultText,
                ));
              });
              _scrollToBottom();
            } else if (type == 'job_failed') {
              final job = event['job'] as Map<String, dynamic>?;
              final jobId = job?['id'] ?? event['job_id'];
              final errText = (job?['error_text'] ?? event['error'] ?? 'Job failed.').toString();
              setState(() {
                _banner = 'Background Job #$jobId failed';
                _messages.add(ChatMessage(
                  sender: 'Brady (Job #$jobId)',
                  text: errText,
                  isError: true,
                ));
              });
              _scrollToBottom();
            } else if (type == 'reminder_due') {
              final rem = event['reminder'] as Map<String, dynamic>?;
              setState(() {
                _banner = 'Reminder due: ${rem?['title'] ?? 'Task'}';
              });
            } else if (type == 'approval_sync') {
              widget.onPendingToolChanged(event['pending_approval'] as Map<String, dynamic>?);
            } else if (type == 'voice_status') {
              if (event['clear_approval'] == true) {
                widget.onPendingToolChanged(null);
              }
              setState(() {
                _voiceStatus = (event['message'] ?? _voiceStatus).toString();
                if (event['live_running'] is bool) {
                  _liveMicActive = event['live_running'] as bool;
                }
                if (event['speak_replies'] is bool) {
                  _speakReplies = event['speak_replies'] as bool;
                }
                if (event['wake_word_enabled'] is bool) {
                  _wakeWordEnabled = event['wake_word_enabled'] as bool;
                }
              });
            } else if (type == 'voice_turn') {
              _recordVoiceTurn(
                turnId: event['turn_id']?.toString(),
                heard: (event['heard'] ?? '').toString().trim(),
                reply: (event['reply'] ?? '').toString().trim(),
                events: (event['tool_events'] as List<dynamic>?) ?? const [],
                approval: event['approval_request'] as Map<String, dynamic>?,
                latencyMs: event['latency_ms'] is int ? event['latency_ms'] as int : null,
                route: event['route']?.toString(),
              );
            }
          } catch (_) {}
        },
        onError: (_) {
          _handleWsDisconnect();
        },
        onDone: () {
          _handleWsDisconnect();
        },
      );
    } catch (_) {
      _handleWsDisconnect();
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _wsReconnectTimer?.cancel();
    _wsSub?.cancel();
    _ws?.sink.close();
    _controller.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  Future<void> _toggleLiveMic() async {
    setState(() => _micBusy = true);
    try {
      final res = _liveMicActive
          ? await widget.client.stopLiveVoice()
          : await widget.client.startLiveVoice();
      if (!mounted) return;
      widget.onConnectionStatusChanged?.call(true);
      setState(() {
        _liveMicActive = (res['live_running'] as bool?) ?? !_liveMicActive;
        _voiceStatus = _liveMicActive ? 'Listening (Always-On)...' : 'Mic Idle';
      });
    } catch (e) {
      if (!mounted) return;
      final errStr = e.toString().replaceFirst('Exception: ', '');
      final offline = _isOfflineError(e);
      if (offline) {
        widget.onConnectionStatusChanged?.call(false);
      }
      setState(() {
        if (offline) _liveMicActive = false;
        _voiceStatus = offline ? _offlineStatusLabel : 'Mic Error';
        _messages.add(ChatMessage(
          sender: offline ? 'Connection Error' : 'Voice Error',
          text: errStr,
          isError: true,
        ));
      });
    } finally {
      if (mounted) setState(() => _micBusy = false);
    }
  }

  Future<void> _triggerSingleMic() async {
    if (_micBusy || _sending) return;
    setState(() {
      _micBusy = true;
      _voiceStatus = 'Listening for 1 command...';
    });
    try {
      final turn = await widget.client.triggerMicTurn(speak: _speakReplies);
      if (!mounted) return;
      final heard = (turn.heard ?? '').trim();
      final reply = turn.reply.trim();
      if (heard.isNotEmpty || reply.isNotEmpty || turn.toolEvents.isNotEmpty || turn.approvalRequest != null) {
        _recordVoiceTurn(
          turnId: turn.turnId,
          heard: heard,
          reply: reply,
          events: turn.toolEvents,
          approval: turn.approvalRequest,
          latencyMs: turn.latencyMs,
          route: turn.route,
        );
      }
      if (reply.isEmpty && heard.isEmpty) {
        setState(() => _voiceStatus = 'No speech detected');
      } else {
        setState(() => _voiceStatus = 'Mic Idle');
      }
    } catch (e) {
      if (!mounted) return;
      final errStr = e.toString().replaceFirst('Exception: ', '');
      final offline = _isOfflineError(e);
      if (offline) {
        widget.onConnectionStatusChanged?.call(false);
      }
      setState(() {
        if (offline) _liveMicActive = false;
        _voiceStatus = offline ? _offlineStatusLabel : 'Mic Error';
        _messages.add(ChatMessage(
          sender: offline ? 'Connection Error' : 'Mic Error',
          text: errStr,
          isError: true,
        ));
      });
    } finally {
      if (mounted) setState(() => _micBusy = false);
    }
  }

  Future<void> _toggleSpeakReplies() async {
    final nextVal = !_speakReplies;
    setState(() => _speakReplies = nextVal);
    try {
      await widget.client.updateVoiceSettings(speakReplies: nextVal);
    } catch (_) {}
  }

  Future<void> _toggleWakeWord() async {
    final nextVal = !_wakeWordEnabled;
    setState(() => _wakeWordEnabled = nextVal);
    try {
      final res = await widget.client.updateVoiceSettings(wakeWordEnabled: nextVal);
      if (!mounted) return;
      setState(() {
        _wakeWordEnabled = (res['wake_word_enabled'] as bool?) ?? nextVal;
        _voiceStatus = _wakeWordEnabled
            ? 'Wake gate ON — say "Brady" to command'
            : 'All-speech listening (may catch background talk)';
      });
    } catch (_) {
      if (mounted) setState(() => _wakeWordEnabled = !nextVal);
    }
  }

  Future<void> _sendMessage({bool runInBackground = false}) async {
    final text = _controller.text.trim();
    if (text.isEmpty || _sending) return;
    _controller.clear();
    setState(() {
      _sending = true;
      _messages.add(ChatMessage(sender: 'You', text: text));
    });
    _scrollToBottom();

    try {
      if (runInBackground) {
        final job = await widget.client.createBackgroundJob(text);
        final jobId = job['job_id'] ?? job['id'];
        if (!mounted) return;
        setState(() {
          _messages.add(ChatMessage(
            sender: 'Brady (Async)',
            text: 'Started background job #$jobId — you can keep chatting!',
          ));
        });
      } else {
        final turn = await widget.client.sendChat(text);
        if (!mounted) return;
        widget.onPendingToolChanged(turn.approvalRequest);
        setState(() {
          _messages.add(ChatMessage(
            sender: 'Brady',
            text: turn.reply,
            toolEvents: turn.toolEvents,
            latencyMs: turn.latencyMs,
            route: turn.route,
          ));
        });
      }
      widget.onConnectionStatusChanged?.call(true);
      _scrollToBottom();
    } catch (e) {
      if (!mounted) return;
      final offline = _isOfflineError(e);
      if (offline) {
        widget.onConnectionStatusChanged?.call(false);
      }
      setState(() {
        if (offline) {
          _liveMicActive = false;
          _voiceStatus = _offlineStatusLabel;
        }
        _messages.add(ChatMessage(
          sender: offline ? 'Connection Error' : 'Error',
          text: e.toString().replaceFirst('Exception: ', ''),
          isError: true,
        ));
      });
      _scrollToBottom();
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  Future<void> _handleInlineApproval(bool approved) async {
    setState(() => _sending = true);
    try {
      final turn = await widget.client.resolveToolApproval(approved);
      if (!mounted) return;
      widget.onPendingToolChanged(turn.approvalRequest);
      setState(() {
        _messages.add(ChatMessage(
          sender: 'Brady',
          text: turn.reply,
          toolEvents: turn.toolEvents,
        ));
      });
      _scrollToBottom();
    } catch (e) {
      if (!mounted) return;
      final isStaleApproval =
          (e is BradyApiException && e.statusCode == 409) ||
          e.toString().contains('No pending tool approval');
      if (isStaleApproval) {
        widget.onPendingToolChanged(null);
        setState(() {
          _voiceStatus = 'Pending approval already cleared.';
        });
      } else {
        setState(() {
          _messages.add(ChatMessage(sender: 'Error', text: e.toString(), isError: true));
        });
        _scrollToBottom();
      }
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;

    return Column(
      children: [
        Container(
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
          decoration: BoxDecoration(
            color: scheme.surfaceContainerLow,
            border: Border(bottom: BorderSide(color: scheme.outlineVariant.withValues(alpha: 0.4))),
          ),
          child: LayoutBuilder(
            builder: (context, constraints) {
              final liveBtn = FilledButton.tonalIcon(
                onPressed: _micBusy ? null : _toggleLiveMic,
                style: _liveMicActive
                    ? FilledButton.styleFrom(
                        backgroundColor: scheme.errorContainer,
                        foregroundColor: scheme.onErrorContainer,
                      )
                    : null,
                icon: Icon(_liveMicActive ? Icons.stop_circle : Icons.hearing),
                label: Text(_liveMicActive ? 'Stop Live Mic' : 'Start Live Mic'),
              );
              final oneTurnBtn = OutlinedButton.icon(
                onPressed: (_micBusy || _sending || _liveMicActive) ? null : _triggerSingleMic,
                icon: const Icon(Icons.mic),
                label: const Text('1-Turn Mic'),
              );
              final muteBtn = IconButton(
                tooltip: _speakReplies ? 'Voice replies ON (click to mute)' : 'Voice replies OFF',
                icon: Icon(_speakReplies ? Icons.volume_up : Icons.volume_off),
                onPressed: _toggleSpeakReplies,
              );
              final wakeChip = FilterChip(
                visualDensity: VisualDensity.compact,
                selected: _wakeWordEnabled,
                avatar: Icon(
                  _wakeWordEnabled ? Icons.record_voice_over : Icons.hearing_outlined,
                  size: 14,
                ),
                label: Text(
                  _wakeWordEnabled ? 'Wake: Brady' : 'All Speech',
                  style: Theme.of(context).textTheme.labelSmall,
                ),
                tooltip: _wakeWordEnabled
                    ? 'Ignoring background chatter unless you say "Brady" (tap to switch)'
                    : 'Listening to all speech (tap to require "Brady")',
                onSelected: (_) => _toggleWakeWord(),
              );
              final statusTxt = Text(
                _voiceStatus,
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: Theme.of(context).textTheme.bodySmall?.copyWith(
                      color: _liveMicActive ? scheme.primary : scheme.onSurfaceVariant,
                    ),
              );
              if (constraints.maxWidth >= 560) {
                return Row(
                  children: [
                    liveBtn,
                    const SizedBox(width: 8),
                    oneTurnBtn,
                    const SizedBox(width: 8),
                    wakeChip,
                    const SizedBox(width: 4),
                    muteBtn,
                    const SizedBox(width: 8),
                    Expanded(child: statusTxt),
                  ],
                );
              }
              return Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  SingleChildScrollView(
                    scrollDirection: Axis.horizontal,
                    child: Row(
                      children: [
                        liveBtn,
                        const SizedBox(width: 8),
                        oneTurnBtn,
                        const SizedBox(width: 8),
                        wakeChip,
                        const SizedBox(width: 4),
                        muteBtn,
                      ],
                    ),
                  ),
                  const SizedBox(height: 4),
                  statusTxt,
                ],
              );
            },
          ),
        ),
        if (_banner != null)
          MaterialBanner(
            content: Text(_banner!),
            actions: [
              TextButton(
                onPressed: () => setState(() => _banner = null),
                child: const Text('Dismiss'),
              ),
            ],
          ),
        Expanded(
          child: _messages.isEmpty
              ? const Center(
                  child: Text('Type a command or click Start Live Mic to talk to Brady.'),
                )
              : ListView.builder(
                  controller: _scrollController,
                  padding: const EdgeInsets.all(14),
                  itemCount: _messages.length,
                  itemBuilder: (context, idx) {
                    final msg = _messages[idx];
                    final isUser = msg.sender.startsWith('You');
                    return Align(
                      alignment: isUser ? Alignment.centerRight : Alignment.centerLeft,
                      child: ConstrainedBox(
                        constraints: const BoxConstraints(maxWidth: 760),
                        child: Card(
                          color: msg.isError
                              ? scheme.errorContainer
                              : isUser
                                  ? scheme.primaryContainer
                                  : scheme.surfaceContainerHighest,
                          child: Padding(
                            padding: const EdgeInsets.all(12),
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  msg.latencyMs != null
                                      ? '${msg.sender} • ${msg.latencyMs}ms${msg.route != null ? " (${msg.route})" : ""}'
                                      : msg.sender,
                                  style: Theme.of(context).textTheme.labelSmall,
                                ),
                                const SizedBox(height: 4),
                                SelectableText(msg.text),
                                if (msg.toolEvents.isNotEmpty) ...[
                                  const SizedBox(height: 8),
                                  Wrap(
                                    spacing: 6,
                                    runSpacing: 4,
                                    children: [
                                      for (final ev in msg.toolEvents)
                                        Chip(
                                          visualDensity: VisualDensity.compact,
                                          avatar: const Icon(Icons.build_circle_outlined, size: 15),
                                          label: Text(
                                            ((ev as Map<String, dynamic>)['tool'] ?? 'tool').toString(),
                                            style: Theme.of(context).textTheme.labelSmall,
                                          ),
                                        ),
                                    ],
                                  ),
                                ],
                              ],
                            ),
                          ),
                        ),
                      ),
                    );
                  },
                ),
        ),
        if (widget.pendingToolApproval != null)
          Card(
            margin: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
            color: scheme.tertiaryContainer,
            child: Padding(
              padding: const EdgeInsets.all(10),
              child: Row(
                children: [
                  Expanded(
                    child: Text(
                      'Approve ${widget.pendingToolApproval!['tool']}? (${widget.pendingToolApproval!['reason'] ?? ''})',
                      style: Theme.of(context).textTheme.bodyMedium,
                    ),
                  ),
                  TextButton(
                    onPressed: _sending ? null : () => _handleInlineApproval(false),
                    child: const Text('Deny'),
                  ),
                  FilledButton(
                    onPressed: _sending ? null : () => _handleInlineApproval(true),
                    child: const Text('Approve'),
                  ),
                ],
              ),
            ),
          ),
        if (_sending) const LinearProgressIndicator(),
        SingleChildScrollView(
          scrollDirection: Axis.horizontal,
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
          child: Row(
            children: [
              for (final preset in const <MapEntry<String, String>>[
                MapEntry('Tile 2 Windows', 'Tile my active work apps side-by-side cleanly'),
                MapEntry('Sort Downloads', 'Plan smart content sorting for Downloads into Receipts, Design Assets, and Contracts'),
                MapEntry('Batch Rename', 'Preview chronological YYYY-MM-DD batch rename in Pictures'),
                MapEntry('PDF to Excel', 'Extract invoice details from PDFs in Downloads and prepare Excel rows'),
                MapEntry('Draft & Park', 'Read what is in my active message box and rewrite it politely without sending'),
              ])
                Padding(
                  padding: const EdgeInsets.only(right: 6),
                  child: ActionChip(
                    visualDensity: VisualDensity.compact,
                    label: Text(preset.key, style: Theme.of(context).textTheme.labelSmall),
                    onPressed: () {
                      _controller.text = preset.value;
                      _controller.selection = TextSelection.fromPosition(
                        TextPosition(offset: _controller.text.length),
                      );
                    },
                  ),
                ),
            ],
          ),
        ),
        Padding(
          padding: const EdgeInsets.fromLTRB(12, 4, 12, 12),
          child: Row(
            children: [
              IconButton(
                tooltip: 'Run as background job',
                icon: const Icon(Icons.playlist_play),
                onPressed: _sending ? null : () => _sendMessage(runInBackground: true),
              ),
              Expanded(
                child: TextField(
                  controller: _controller,
                  textInputAction: TextInputAction.send,
                  onSubmitted: (_) => _sendMessage(),
                  decoration: const InputDecoration(
                    hintText: 'Ask Brady anything (or press Alt+Space from anywhere)...',
                    border: OutlineInputBorder(),
                    isDense: true,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              FilledButton(
                onPressed: _sending ? null : () => _sendMessage(),
                child: const Icon(Icons.send),
              ),
            ],
          ),
        ),
      ],
    );
  }
}
