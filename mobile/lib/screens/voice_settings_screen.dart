import 'package:flutter/material.dart';
import '../services/brady_api_client.dart';
import '../theme/brady_theme.dart';

class VoiceSettingsScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final bool isActive;
  final ValueChanged<bool>? onConnectionStatusChanged;

  const VoiceSettingsScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.isActive = false,
    this.onConnectionStatusChanged,
  });

  @override
  State<VoiceSettingsScreen> createState() => _VoiceSettingsScreenState();
}

class _VoiceSettingsScreenState extends State<VoiceSettingsScreen> {
  Map<String, dynamic> _speakerStatus = const {};
  Map<String, dynamic> _voiceStatus = const {};
  Map<String, dynamic> _brainStatus = const {};
  bool _loading = false;
  bool _enrolling = false;
  bool _isError = false;
  String? _statusMsg;

  bool _isOfflineError(Object e) {
    final lower = e.toString().toLowerCase();
    return lower.contains('refused') ||
        lower.contains('errno = 1225') ||
        lower.contains('errno = 111') ||
        lower.contains('timed out') ||
        lower.contains('timeoutexception') ||
        lower.contains('socket');
  }

  @override
  void initState() {
    super.initState();
    _loadAll();
  }

  @override
  void didUpdateWidget(covariant VoiceSettingsScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.connectionVersion != oldWidget.connectionVersion ||
        (widget.isActive && !oldWidget.isActive)) {
      _loadAll();
    }
  }

  Future<void> _loadAll() async {
    setState(() {
      _loading = true;
      _isError = false;
      _statusMsg = null;
    });
    try {
      final results = await Future.wait([
        widget.client.getSpeakerStatus(),
        widget.client.getVoiceStatus(),
        widget.client.getBrainStatus().catchError((_) => <String, dynamic>{}),
      ]);
      widget.onConnectionStatusChanged?.call(true);
      if (!mounted) return;
      setState(() {
        _speakerStatus = results[0];
        _voiceStatus = results[1];
        _brainStatus = results[2];
        _isError = false;
      });
    } catch (e) {
      final offline = _isOfflineError(e);
      if (offline) {
        widget.onConnectionStatusChanged?.call(false);
      }
      if (!mounted) return;
      final clean = e.toString().replaceFirst('Exception: ', '');
      setState(() {
        _isError = true;
        _statusMsg = offline
            ? 'Brady Core is offline — cannot load voice settings until Core is running.\n$clean'
            : clean;
      });
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _enrollFromMic() async {
    setState(() {
      _enrolling = true;
      _isError = false;
      _statusMsg = 'Listening for 5 voice phrases on your PC mic... Speak clearly when prompted.';
    });
    try {
      final res = await widget.client.enrollSpeakerFromMic(phrases: 5);
      widget.onConnectionStatusChanged?.call(true);
      if (!mounted) return;
      setState(() {
        _isError = false;
        _statusMsg =
            'Enrolled ${res['engine']} (${res['sample_count']} phrases, consistency=${res['consistency_min']}-${res['consistency_mean']}, threshold=${res['threshold']}).';
      });
      await _loadAll();
    } catch (e) {
      final offline = _isOfflineError(e);
      if (offline) widget.onConnectionStatusChanged?.call(false);
      if (!mounted) return;
      setState(() {
        _isError = true;
        _statusMsg = e.toString().replaceFirst('Exception: ', '');
      });
    } finally {
      if (mounted) setState(() => _enrolling = false);
    }
  }

  Future<void> _deleteVoiceprint() async {
    setState(() {
      _loading = true;
      _isError = false;
    });
    try {
      final res = await widget.client.deleteSpeakerEnroll();
      widget.onConnectionStatusChanged?.call(true);
      if (!mounted) return;
      setState(() {
        _isError = false;
        _statusMsg = (res['deleted'] == true)
            ? 'Deleted enrolled owner voiceprint.'
            : 'No enrolled voiceprint found.';
      });
      await _loadAll();
    } catch (e) {
      final offline = _isOfflineError(e);
      if (offline) widget.onConnectionStatusChanged?.call(false);
      if (!mounted) return;
      setState(() {
        _isError = true;
        _statusMsg = e.toString().replaceFirst('Exception: ', '');
      });
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _updateVoice({
    bool? speakReplies,
    String? voiceReplyMode,
    bool? wakeWordEnabled,
    String? ttsVoice,
    String? sttModel,
    bool? fastTts,
    String? liveEngine,
    String? brainMode,
    bool? preferLocalVision,
    String? localVlmModel,
    String? localChatModel,
    String? cloudModel,
    String? geminiLiveModel,
  }) async {
    setState(() {
      _loading = true;
      _isError = false;
    });
    try {
      final updated = await widget.client.updateVoiceSettings(
        speakReplies: speakReplies,
        voiceReplyMode: voiceReplyMode,
        wakeWordEnabled: wakeWordEnabled,
        ttsVoice: ttsVoice,
        sttModel: sttModel,
        fastTts: fastTts,
        liveEngine: liveEngine,
        brainMode: brainMode,
        preferLocalVision: preferLocalVision,
        localVlmModel: localVlmModel,
        localChatModel: localChatModel,
        cloudModel: cloudModel,
        geminiLiveModel: geminiLiveModel,
      );
      widget.onConnectionStatusChanged?.call(true);
      final brain = await widget.client.getBrainStatus().catchError((_) => _brainStatus);
      if (!mounted) return;
      setState(() {
        _voiceStatus = updated;
        _brainStatus = brain;
        _isError = false;
        _statusMsg = 'Voice & engine settings updated (${updated['brain_mode'] ?? brainMode ?? 'ok'}).';
      });
    } catch (e) {
      final offline = _isOfflineError(e);
      if (offline) {
        widget.onConnectionStatusChanged?.call(false);
      }
      if (!mounted) return;
      final clean = e.toString().replaceFirst('Exception: ', '');
      setState(() {
        _isError = true;
        _statusMsg = offline
            ? 'Brady Core is offline — cannot change mode until Core is running.\n$clean'
            : clean;
      });
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _previewVoice(String voiceName, bool fastTts) async {
    setState(() {
      _loading = true;
      _isError = false;
      _statusMsg = 'Playing "$voiceName" voice preview...';
    });
    try {
      final res = await widget.client.previewVoice(ttsVoice: voiceName, fastTts: fastTts);
      widget.onConnectionStatusChanged?.call(true);
      if (!mounted) return;
      setState(() {
        _isError = false;
        _statusMsg = res['played'] == true
            ? 'Previewed "${res['voice']}" (${res['provider']}).'
            : 'Preview did not play audio.';
      });
    } catch (e) {
      final offline = _isOfflineError(e);
      if (offline) widget.onConnectionStatusChanged?.call(false);
      if (!mounted) return;
      setState(() {
        _isError = true;
        _statusMsg = e.toString().replaceFirst('Exception: ', '');
      });
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final enrolled = _speakerStatus['enrolled'] == true;
    final engine = (_speakerStatus['engine'] ?? 'neural_campplus_512').toString();
    final threshold = _speakerStatus['threshold'] ?? 0.40;
    final samples = _speakerStatus['sample_count'] ?? 0;

    final speakReplies = (_voiceStatus['speak_replies'] as bool?) ?? true;
    final voiceReplyMode = const ['smart', 'always', 'off']
            .contains((_voiceStatus['voice_reply_mode'] ?? 'smart').toString())
        ? (_voiceStatus['voice_reply_mode'] ?? 'smart').toString()
        : 'smart';
    final wakeWord = (_voiceStatus['wake_word_enabled'] as bool?) ?? true;
    final fastTts = (_voiceStatus['fast_tts'] as bool?) ?? false;
    final liveEngine = (_voiceStatus['live_engine'] ?? 'whisper').toString();
    final activeStt = (_voiceStatus['stt_model'] ?? 'tiny.en').toString();
    final sttModels = (_voiceStatus['stt_models'] as List<dynamic>?)
            ?.map((e) => e.toString())
            .toList() ??
        const ['tiny.en', 'base.en', 'small.en'];
    final brainMode = const ['local', 'hybrid', 'cloud'].contains((_voiceStatus['brain_mode'] ?? 'hybrid').toString())
        ? (_voiceStatus['brain_mode'] ?? 'hybrid').toString()
        : 'hybrid';
    final preferLocalVision = (_voiceStatus['prefer_local_vision'] as bool?) ?? false;
    final localVlmModel = (_voiceStatus['local_vlm_model'] ?? 'qwen3-vl:2b').toString();
    final localChatModel = (_voiceStatus['local_chat_model'] ?? '').toString();
    final cloudModel = (_voiceStatus['cloud_model'] ?? 'gemini-3.1-flash-lite').toString();
    final cloudModels = (_voiceStatus['cloud_models'] as List<dynamic>?)
            ?.map((e) => e.toString())
            .toList() ??
        const ['gemini-3.1-flash-lite', 'gemini-3.5-flash-lite', 'gemini-3.6-flash', 'gemini-3.8-flash'];
    final geminiLiveModel = (_voiceStatus['gemini_live_model'] ?? 'gemini-3.1-flash-live-preview').toString();
    final geminiLiveModels = (_voiceStatus['gemini_live_models'] as List<dynamic>?)
            ?.map((e) => e.toString())
            .toList() ??
        const ['gemini-3.1-flash-live-preview', 'gemini-3.8-live', 'gemini-4-live', 'gemini-2.5-flash-native-audio-latest'];
    final localServer = (_brainStatus['local_server'] as Map<String, dynamic>?) ?? const {};
    final installedLocalModels = ((localServer['models'] as List<dynamic>?) ?? const [])
        .map((e) => e.toString())
        .where((e) => e.isNotEmpty)
        .toList();
    final localVlmItems = <String, String>{
      'qwen3-vl:2b': 'qwen3-vl:2b (Local Vision)',
      'qwen2.5vl:3b': 'qwen2.5vl:3b (UI Grounding)',
      'gemma3:4b': 'gemma3:4b (General Vision)',
      for (final m in installedLocalModels) m: '$m (installed)',
    };
    final localChatItems = <String, String>{
      '': 'Auto (prefer fast qwen2.5:1.5b)',
      'qwen2.5:1.5b': 'qwen2.5:1.5b (Fast CPU Tools)',
      'qwen3-vl:2b': 'qwen3-vl:2b (Thinking VLM)',
      for (final m in installedLocalModels) m: '$m (installed)',
    };
    final localOnline = localServer['available'] == true;
    final serverOnline = localServer['server_online'] == true;
    final modelInstalled = localServer['model_installed'] == true;
    final activeVoice = (_voiceStatus['tts_voice'] ?? 'batman').toString();
    final presets = (_voiceStatus['tts_presets'] as List<dynamic>?)
            ?.map((e) => e.toString())
            .toList() ??
        const ['batman', 'dark_knight', 'andrew', 'aria', 'prabhat'];
    final sttLabel = brainMode == 'local' ? 'Whisper ($activeStt) • Local' : 'Whisper ($activeStt)';
    final llmLabel = brainMode == 'local'
        ? 'Ollama (${localChatModel.isEmpty ? localServer['chat_model'] ?? localVlmModel : localChatModel})'
        : brainMode == 'cloud'
            ? 'Gemini ($cloudModel)'
            : 'Hybrid ($cloudModel → Ollama)';
    final visionLabel = (brainMode == 'local' || (brainMode == 'hybrid' && preferLocalVision))
        ? 'Local ($localVlmModel)'
        : 'Cloud ($cloudModel)';
    final ttsLabel = fastTts ? 'Piper ($activeVoice)' : 'Edge Neural ($activeVoice)';
    final liveLabel = liveEngine == 'gemini_live' ? 'Gemini Live ($geminiLiveModel)' : 'Whisper + Fast Router';

    return RefreshIndicator(
      onRefresh: _loadAll,
      child: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          if (_loading || _enrolling) const LinearProgressIndicator(),
          if (_statusMsg != null)
            Card(
              color: _isError
                  ? Theme.of(context).colorScheme.errorContainer
                  : Theme.of(context).colorScheme.secondaryContainer,
              child: Padding(
                padding: const EdgeInsets.all(12),
                child: Text(
                  _statusMsg!,
                  style: TextStyle(
                    color: _isError
                        ? Theme.of(context).colorScheme.onErrorContainer
                        : Theme.of(context).colorScheme.onSecondaryContainer,
                  ),
                ),
              ),
            ),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Icon(
                        enrolled ? Icons.verified_user_outlined : Icons.shield_outlined,
                        color: enrolled ? const Color(0xFF7EC09E) : const Color(0xFFC4B39B),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text('Owner Voiceprint Lock', style: Theme.of(context).textTheme.titleMedium),
                      ),
                      IconButton(
                        tooltip: 'Refresh status',
                        icon: const Icon(Icons.refresh),
                        onPressed: (_loading || _enrolling) ? null : _loadAll,
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  Text('Status: ${enrolled ? "Enrolled ($samples samples)" : "Not enrolled"}'),
                  Text('Engine: $engine • Threshold: $threshold'),
                  const SizedBox(height: 12),
                  Wrap(
                    spacing: 10,
                    runSpacing: 8,
                    children: [
                      FilledButton.icon(
                        onPressed: (_enrolling || _loading || enrolled) ? null : _enrollFromMic,
                        icon: const Icon(Icons.record_voice_over_outlined, size: 18),
                        label: Text(_enrolling ? 'Recording 5 Phrases...' : 'Enroll Voiceprint (PC Mic)'),
                      ),
                      OutlinedButton.icon(
                        onPressed: (_enrolling || _loading || !enrolled) ? null : _deleteVoiceprint,
                        icon: const Icon(Icons.delete_outline),
                        label: const Text('Delete Existing Voiceprint'),
                      ),
                    ],
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('Speech & Listening Behavior', style: Theme.of(context).textTheme.titleMedium),
                  const SizedBox(height: 8),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('Speak Replies (TTS)'),
                    subtitle: const Text('Master voice output toggle (use mode below to stay silent on actions)'),
                    value: speakReplies,
                    onChanged: _loading ? null : (v) => _updateVoice(speakReplies: v),
                  ),
                  _buildDropdownSetting(
                    label: 'Voice Reply Mode:',
                    maxWidth: 280,
                    value: voiceReplyMode,
                    items: const {
                      'smart': 'Smart — Silent on live actions (Fastest)',
                      'always': 'Always — Speak every reply',
                      'off': 'Off — Never speak aloud',
                    },
                    onChanged: (v) {
                      if (!_loading) _updateVoice(voiceReplyMode: v);
                    },
                  ),
                  const SizedBox(height: 6),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('Require "Hey Brady" Wake Word'),
                    subtitle: const Text('ON (Recommended): ignores background conversations unless you say "Brady" • OFF: listens to all speech'),
                    value: wakeWord,
                    onChanged: _loading ? null : (v) => _updateVoice(wakeWordEnabled: v),
                  ),
                  const SizedBox(height: 8),
                  Wrap(
                    crossAxisAlignment: WrapCrossAlignment.center,
                    spacing: 8,
                    runSpacing: 6,
                    children: [
                      _buildDropdownSetting(
                        label: 'TTS Voice Style:',
                        maxWidth: 250,
                        value: presets.contains(activeVoice) ? activeVoice : presets.first,
                        items: {
                          for (final p in presets)
                            p: const {
                                  'batman': 'batman (Deep Vigilante DSP)',
                                  'dark_knight': 'dark_knight (Ultra-Deep Armored DSP)',
                                  'villain': 'villain (Masked Sci-Fi DSP)',
                                  'ogre': 'ogre (Giant Monster DSP)',
                                  'robot': 'robot (Metallic Bot DSP)',
                                  'chipmunk': 'chipmunk (Squeaky Cartoon DSP)',
                                  'elf': 'elf (Cheerful Tiny Helper DSP)',
                                  'pirate': 'pirate (Gruff Buccaneer DSP)',
                                  'wizard': 'wizard (Wise Sage DSP)',
                                  'alien': 'alien (Wobbly Extraterrestrial DSP)',
                                  'announcer': 'announcer (Cartoon Narrator DSP)',
                                }[p] ??
                                p,
                        },
                        onChanged: (val) => _updateVoice(ttsVoice: val),
                      ),
                      OutlinedButton.icon(
                        onPressed: _loading ? null : () => _previewVoice(activeVoice, fastTts),
                        icon: const Icon(Icons.volume_up_outlined, size: 16),
                        label: const Text('Preview'),
                      ),
                    ],
                  ),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('Low-Latency Offline Speech (Fast TTS)'),
                    subtitle: const Text('ON: 3 local Piper neural voices + cartoon/Batman DSP • OFF: all Edge neural voices + DSP'),
                    value: fastTts,
                    onChanged: _loading ? null : (v) => _updateVoice(fastTts: v),
                  ),
                  _buildDropdownSetting(
                    label: 'Live Mic Engine:',
                    maxWidth: 320,
                    value: brainMode == 'local'
                        ? 'whisper'
                        : (const ['whisper', 'gemini_live'].contains(liveEngine) ? liveEngine : 'whisper'),
                    items: {
                      'whisper': 'Whisper + Speaker Lock (Fast Router)',
                      if (brainMode != 'local') 'gemini_live': 'Gemini Live Audio Stream (Real-time)',
                    },
                    onChanged: (val) => _updateVoice(liveEngine: val),
                  ),
                  if (brainMode != 'local' && liveEngine == 'gemini_live')
                    _buildDropdownSetting(
                      label: 'Gemini Live Model:',
                      maxWidth: 300,
                      value: geminiLiveModels.contains(geminiLiveModel) ? geminiLiveModel : geminiLiveModels.first,
                      items: {
                        for (final m in geminiLiveModels)
                          m: m == 'gemini-3.1-flash-live-preview' ? '$m (Recommended)' : m,
                      },
                      onChanged: (val) => _updateVoice(geminiLiveModel: val),
                    ),
                  _buildDropdownSetting(
                    label: 'Whisper STT Speed:',
                    maxWidth: 260,
                    value: sttModels.contains(activeStt) ? activeStt : sttModels.first,
                    items: {
                      for (final m in sttModels) m: m == 'tiny.en' ? 'tiny.en (Fastest CPU)' : m,
                    },
                    onChanged: (val) => _updateVoice(sttModel: val),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Icon(
                        brainMode == 'local'
                            ? Icons.offline_bolt_outlined
                            : brainMode == 'cloud'
                                ? Icons.cloud_outlined
                                : Icons.hub_outlined,
                        color: brainMode == 'local'
                            ? const Color(0xFF7EC09E)
                            : brainMode == 'cloud'
                                ? const Color(0xFF8FB4C7)
                                : const Color(0xFFC4B39B),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text('Hybrid Brain & Local VLM Router', style: Theme.of(context).textTheme.titleMedium),
                      ),
                    ],
                  ),
                  const SizedBox(height: 10),
                  SizedBox(
                    width: double.infinity,
                    child: SegmentedButton<String>(
                      segments: const [
                        ButtonSegment(value: 'local', icon: Icon(Icons.wifi_off_outlined, size: 16), label: Text('Local')),
                        ButtonSegment(value: 'hybrid', icon: Icon(Icons.hub_outlined, size: 16), label: Text('Hybrid')),
                        ButtonSegment(value: 'cloud', icon: Icon(Icons.cloud_outlined, size: 16), label: Text('Cloud')),
                      ],
                      selected: {brainMode},
                      onSelectionChanged: _loading ? null : (sel) => _updateVoice(brainMode: sel.first),
                    ),
                  ),
                  const SizedBox(height: 10),
                  Wrap(
                    spacing: 6,
                    runSpacing: 6,
                    children: [
                      _pipelineChip('STT', sttLabel, true),
                      _pipelineChip('LLM', llmLabel, brainMode == 'local'),
                      _pipelineChip('Vision', visionLabel, brainMode == 'local' || (brainMode == 'hybrid' && preferLocalVision)),
                      _pipelineChip('TTS', ttsLabel, fastTts),
                      _pipelineChip('Live', liveLabel, liveEngine != 'gemini_live'),
                    ],
                  ),
                  const SizedBox(height: 10),
                  Text(
                    localOnline
                        ? 'Local Ollama online (${installedLocalModels.join(', ')})'
                        : serverOnline && !modelInstalled
                            ? 'Ollama server online, but "$localVlmModel" is not pulled (run: ollama pull $localVlmModel)'
                            : 'Local VLM offline (start Ollama / OpenVINO on 127.0.0.1:11434 to enable)',
                  ),
                  const SizedBox(height: 8),
                  _buildDropdownSetting(
                    label: 'Cloud Gemini Model:',
                    maxWidth: 300,
                    value: cloudModels.contains(cloudModel) ? cloudModel : cloudModels.first,
                    items: {
                      for (final m in cloudModels)
                        m: m == 'gemini-3.1-flash-lite'
                            ? '$m (Fastest Free Tier)'
                            : m,
                    },
                    onChanged: (val) => _updateVoice(cloudModel: val),
                  ),
                  _buildDropdownSetting(
                    label: 'Local Text/Tool Model:',
                    maxWidth: 300,
                    value: localChatItems.containsKey(localChatModel) ? localChatModel : '',
                    items: localChatItems,
                    onChanged: (val) => _updateVoice(localChatModel: val),
                  ),
                  _buildDropdownSetting(
                    label: 'Local VLM Model:',
                    maxWidth: 300,
                    value: localVlmItems.containsKey(localVlmModel) ? localVlmModel : 'qwen3-vl:2b',
                    items: localVlmItems,
                    onChanged: (val) => _updateVoice(localVlmModel: val),
                  ),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('Use Local VLM for Screen Captures'),
                    subtitle: const Text('Route visual clicks & screenshots to local Qwen-VL when server is online'),
                    value: brainMode == 'local' ? true : preferLocalVision,
                    onChanged: (_loading || brainMode == 'local') ? null : (v) => _updateVoice(preferLocalVision: v),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          const Card(
            child: ListTile(
              leading: Icon(Icons.keyboard_outlined),
              title: Text('Windows Desktop Shortcuts'),
              subtitle: Text(
                'Alt+Space opens the Quick Command bar from anywhere. '
                'Double-Esc stops Brady immediately. Moving your mouse or typing while Brady clicks '
                'hands control right back to you automatically.',
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _pipelineChip(String label, String value, bool isLocal) {
    return Chip(
      visualDensity: VisualDensity.compact,
      avatar: Icon(
        isLocal ? Icons.memory_outlined : Icons.cloud_outlined,
        size: 14,
        color: isLocal ? const Color(0xFF7EC09E) : const Color(0xFF8FB4C7),
      ),
      label: Text('$label: $value', style: const TextStyle(fontSize: 11)),
    );
  }

  Widget _buildDropdownSetting({
    required String label,
    required double maxWidth,
    required String value,
    required Map<String, String> items,
    required ValueChanged<String> onChanged,
  }) {
    final safeValue = items.containsKey(value) ? value : items.keys.first;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Wrap(
        crossAxisAlignment: WrapCrossAlignment.center,
        spacing: 12,
        runSpacing: 6,
        children: [
          Text(label),
          BradyGlassDropdown<String>(
            value: safeValue,
            items: items,
            maxWidth: maxWidth,
            enabled: !_loading,
            onChanged: onChanged,
          ),
        ],
      ),
    );
  }
}
