import 'package:flutter/material.dart';
import '../services/brady_api_client.dart';

class InspectorScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final bool isActive;

  const InspectorScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.isActive = false,
  });

  @override
  State<InspectorScreen> createState() => _InspectorScreenState();
}

class _InspectorScreenState extends State<InspectorScreen> {
  List<dynamic> _memories = const [];
  List<dynamic> _projects = const [];
  List<dynamic> _tasks = const [];
  List<dynamic> _reminders = const [];
  List<dynamic> _jobs = const [];
  List<dynamic> _auditLogs = const [];
  bool _loading = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    _loadAll();
  }

  @override
  void didUpdateWidget(covariant InspectorScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.connectionVersion != oldWidget.connectionVersion ||
        (widget.isActive && !oldWidget.isActive)) {
      _loadAll();
    }
  }

  Future<void> _loadAll() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final results = await Future.wait([
        widget.client.listMemories(),
        widget.client.listProjects(),
        widget.client.listTasks(),
        widget.client.listReminders(),
        widget.client.listJobs(),
        widget.client.listAuditLogs(),
      ]);
      if (!mounted) return;
      setState(() {
        _memories = results[0];
        _projects = results[1];
        _tasks = results[2];
        _reminders = results[3];
        _jobs = results[4];
        _auditLogs = results[5];
      });
    } catch (e) {
      if (!mounted) return;
      setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _safeAction(Future<void> Function() action) async {
    try {
      await action();
      await _loadAll();
    } catch (e) {
      if (!mounted) return;
      setState(() => _error = e.toString());
    }
  }

  @override
  Widget build(BuildContext context) {
    return RefreshIndicator(
      onRefresh: _loadAll,
      child: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          if (_loading) const LinearProgressIndicator(),
          Row(
            children: [
              Expanded(
                child: Text('Memory, Tasks & Audit', style: Theme.of(context).textTheme.titleMedium),
              ),
              IconButton(
                tooltip: 'Refresh memory inspector',
                icon: const Icon(Icons.refresh),
                onPressed: _loading ? null : _loadAll,
              ),
            ],
          ),
          if (_error != null)
            Card(
              color: Theme.of(context).colorScheme.errorContainer,
              child: Padding(
                padding: const EdgeInsets.all(12),
                child: Text(_error!),
              ),
            ),
          _buildSection(
            title: 'Active Projects (${_projects.length})',
            items: _projects,
            tileBuilder: (p) => ListTile(
              leading: const Icon(Icons.folder_special),
              title: Text((p['name'] ?? '').toString()),
              subtitle: Text((p['current_progress'] ?? p['status'] ?? '').toString()),
            ),
          ),
          _buildSection(
            title: 'Pending Tasks (${_tasks.length})',
            items: _tasks,
            tileBuilder: (t) => ListTile(
              leading: const Icon(Icons.check_box_outline_blank),
              title: Text((t['title'] ?? '').toString()),
              subtitle: Text((t['deadline'] ?? 'No deadline').toString()),
              trailing: IconButton(
                tooltip: 'Mark completed',
                icon: const Icon(Icons.check_circle_outline),
                onPressed: () => _safeAction(() => widget.client.completeTask(t['id'] as int)),
              ),
            ),
          ),
          _buildSection(
            title: 'Reminders (${_reminders.length})',
            items: _reminders,
            tileBuilder: (r) => ListTile(
              leading: const Icon(Icons.alarm),
              title: Text((r['title'] ?? '').toString()),
              subtitle: Text((r['remind_at'] ?? '').toString()),
              trailing: IconButton(
                tooltip: 'Cancel reminder',
                icon: const Icon(Icons.cancel_outlined),
                onPressed: () => _safeAction(() => widget.client.cancelReminder(r['id'] as int)),
              ),
            ),
          ),
          _buildSection(
            title: 'Background Jobs (${_jobs.length})',
            items: _jobs,
            tileBuilder: (j) => ListTile(
              leading: const Icon(Icons.work_history),
              title: Text('#${j['id']} [${j['status']}] ${j['prompt']}'),
              subtitle: Text((j['result_text'] ?? j['error_text'] ?? '').toString()),
            ),
          ),
          _buildSection(
            title: 'Saved Memories (${_memories.length})',
            items: _memories,
            tileBuilder: (m) => ListTile(
              leading: const Icon(Icons.psychology),
              title: Text((m['content'] ?? '').toString()),
              subtitle: Text('${m['category'] ?? 'general'} • ${m['status'] ?? 'active'}'),
              trailing: IconButton(
                icon: const Icon(Icons.delete_outline),
                onPressed: () => _safeAction(() => widget.client.deleteMemory(m['id'] as int)),
              ),
            ),
          ),
          _buildSection(
            title: 'Safety Audit Log (${_auditLogs.length})',
            items: _auditLogs,
            tileBuilder: (a) => ListTile(
              leading: const Icon(Icons.security),
              title: Text('${a['tool_name']} → ${a['decision']}'),
              subtitle: Text('${a['risk_tier']} • ${a['outcome_summary'] ?? ''}'),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildSection({
    required String title,
    required List<dynamic> items,
    required Widget Function(Map<String, dynamic>) tileBuilder,
  }) {
    return ExpansionTile(
      initiallyExpanded: items.isNotEmpty,
      title: Text(title),
      children: items.isEmpty
          ? const [ListTile(title: Text('None yet'))]
          : [for (final item in items) tileBuilder(item as Map<String, dynamic>)],
    );
  }
}
