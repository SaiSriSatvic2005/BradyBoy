import 'dart:convert';
import 'package:flutter/material.dart';
import '../services/brady_api_client.dart';

class ApprovalsScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final bool isActive;
  final Map<String, dynamic>? pendingToolApproval;
  final ValueChanged<Map<String, dynamic>?> onPendingToolChanged;

  const ApprovalsScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.isActive = false,
    required this.pendingToolApproval,
    required this.onPendingToolChanged,
  });

  @override
  State<ApprovalsScreen> createState() => _ApprovalsScreenState();
}

class _ApprovalsScreenState extends State<ApprovalsScreen> {
  List<dynamic> _pendingPrefs = const [];
  bool _loading = false;
  String? _statusMsg;

  @override
  void initState() {
    super.initState();
    _refreshPreferences();
  }

  @override
  void didUpdateWidget(covariant ApprovalsScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.connectionVersion != oldWidget.connectionVersion ||
        (widget.isActive && !oldWidget.isActive)) {
      _refreshPreferences();
    }
  }

  Future<void> _refreshPreferences() async {
    setState(() {
      _loading = true;
      _statusMsg = null;
    });
    try {
      final prefsFuture = widget.client.listPendingPreferences();
      final pendingFuture = widget.client.getPendingApproval().then<Map<String, dynamic>?>((v) => v);
      final prefs = await prefsFuture;
      if (!mounted) return;
      setState(() => _pendingPrefs = prefs);
      try {
        final pending = await pendingFuture;
        if (mounted) widget.onPendingToolChanged(pending);
      } catch (_) {
        // Preserve existing approval card on transient network errors instead of wiping it!
      }
    } catch (e) {
      if (!mounted) return;
      setState(() => _statusMsg = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _resolveTool(bool approved) async {
    final approvalId = widget.pendingToolApproval?['approval_id']?.toString();
    setState(() => _loading = true);
    try {
      final turn = await widget.client.resolveToolApproval(approved, approvalId: approvalId);
      if (!mounted) return;
      widget.onPendingToolChanged(turn.approvalRequest);
      setState(() => _statusMsg = turn.reply);
    } catch (e) {
      if (!mounted) return;
      final isStaleApproval =
          (e is BradyApiException && e.statusCode == 409) ||
          e.toString().contains('No pending tool approval');
      if (isStaleApproval) {
        widget.onPendingToolChanged(null);
        setState(() => _statusMsg = 'No pending tool approval remained.');
      } else {
        setState(() => _statusMsg = e.toString());
      }
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _resolvePreference(int pendingId, String choice) async {
    setState(() => _loading = true);
    try {
      final res = await widget.client.resolvePreference(pendingId, choice);
      if (!mounted) return;
      setState(() => _statusMsg = (res['message'] ?? 'Updated').toString());
      await _refreshPreferences();
    } catch (e) {
      if (!mounted) return;
      setState(() => _statusMsg = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final toolReq = widget.pendingToolApproval;

    return RefreshIndicator(
      onRefresh: _refreshPreferences,
      child: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          if (_loading) const LinearProgressIndicator(),
          if (_statusMsg != null)
            Card(
              color: Theme.of(context).colorScheme.secondaryContainer,
              child: Padding(
                padding: const EdgeInsets.all(12),
                child: Text(_statusMsg!),
              ),
            ),
          Row(
            children: [
              Expanded(
                child: Text('Sensitive Tool Actions', style: Theme.of(context).textTheme.titleMedium),
              ),
              IconButton(
                tooltip: 'Refresh approvals',
                icon: const Icon(Icons.refresh),
                onPressed: _loading ? null : _refreshPreferences,
              ),
            ],
          ),
          const SizedBox(height: 8),
          if (toolReq == null)
            const Card(
              child: ListTile(
                leading: Icon(Icons.verified_user_outlined),
                title: Text('No pending tool approvals'),
                subtitle: Text('Tier-2 OS, browser, camera, or power requests appear here.'),
              ),
            )
          else
            Builder(
              builder: (context) {
                final disp = toolReq['display'] as Map<String, dynamic>?;
                final title = (disp?['title'] ?? 'Allow ${toolReq['tool']}?').toString();
                final body = (disp?['body'] ?? toolReq['reason'] ?? '').toString();
                final intent = (disp?['intent'] ?? '').toString();
                final cta = (disp?['cta'] ?? 'Approve').toString();
                final rawImg = (toolReq['preview_image'] ?? '').toString();
                final b64Idx = rawImg.indexOf('base64,');
                dynamic imgBytes;
                if (b64Idx >= 0) {
                  try {
                    imgBytes = base64Decode(rawImg.substring(b64Idx + 7));
                  } catch (_) {
                    imgBytes = null;
                  }
                }
                return Card(
                  color: Theme.of(context).colorScheme.tertiaryContainer,
                  child: Padding(
                    padding: const EdgeInsets.all(16),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(title, style: Theme.of(context).textTheme.titleMedium),
                        if (body.isNotEmpty) ...[
                          const SizedBox(height: 6),
                          Text(body),
                        ],
                        if (intent.isNotEmpty) ...[
                          const SizedBox(height: 4),
                          Text('Why: $intent', style: Theme.of(context).textTheme.bodySmall),
                        ],
                        if (imgBytes != null) ...[
                          const SizedBox(height: 10),
                          ClipRRect(
                            borderRadius: BorderRadius.circular(10),
                            child: Image.memory(imgBytes, height: 140, fit: BoxFit.cover),
                          ),
                        ],
                        ExpansionTile(
                          tilePadding: EdgeInsets.zero,
                          title: const Text('Technical details', style: TextStyle(fontSize: 12)),
                          children: [
                            Align(
                              alignment: Alignment.centerLeft,
                              child: Text('Tool: ${toolReq['tool']}\nArgs: ${toolReq['args'] ?? '{}'}',
                                  style: const TextStyle(fontSize: 11.5)),
                            ),
                          ],
                        ),
                        const SizedBox(height: 8),
                        Row(
                          mainAxisAlignment: MainAxisAlignment.end,
                          children: [
                            OutlinedButton(
                              onPressed: _loading ? null : () => _resolveTool(false),
                              child: const Text('Not now'),
                            ),
                            const SizedBox(width: 12),
                            FilledButton(
                              onPressed: _loading ? null : () => _resolveTool(true),
                              child: Text(cta),
                            ),
                          ],
                        ),
                      ],
                    ),
                  ),
                );
              },
            ),
          const SizedBox(height: 20),
          Text('Pending Learned Preferences', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 8),
          if (_pendingPrefs.isEmpty)
            const Card(
              child: ListTile(
                title: Text('No pending preference suggestions'),
                subtitle: Text('Repeated behavioral patterns awaiting your confirmation appear here.'),
              ),
            )
          else
            for (final item in _pendingPrefs)
              Card(
                child: Padding(
                  padding: const EdgeInsets.all(12),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        (item['preference'] ?? '').toString(),
                        style: Theme.of(context).textTheme.bodyLarge,
                      ),
                      const SizedBox(height: 4),
                      Text('Observed ${item['occurrences']} times (${item['event_type']})'),
                      const SizedBox(height: 8),
                      Wrap(
                        spacing: 8,
                        children: [
                          FilledButton(
                            onPressed: () => _resolvePreference(item['id'] as int, 'yes'),
                            child: const Text('Save Preference'),
                          ),
                          OutlinedButton(
                            onPressed: () => _resolvePreference(item['id'] as int, 'later'),
                            child: const Text('Later'),
                          ),
                          TextButton(
                            onPressed: () => _resolvePreference(item['id'] as int, 'no'),
                            child: const Text('Reject'),
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              ),
        ],
      ),
    );
  }
}
