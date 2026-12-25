import 'package:flutter/material.dart';
import '../services/brady_api_client.dart';

class InspectorScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final bool isActive;
  final ValueChanged<int>? onUnreadRemindersChanged;

  const InspectorScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.isActive = false,
    this.onUnreadRemindersChanged,
  });

  @override
  State<InspectorScreen> createState() => _InspectorScreenState();
}

class _InspectorScreenState extends State<InspectorScreen> {
  final TextEditingController _quickRemCtrl = TextEditingController();
  final TextEditingController _memSearchCtrl = TextEditingController();
  final TextEditingController _recallSearchCtrl = TextEditingController();
  List<dynamic> _memories = const [];
  List<dynamic> _projects = const [];
  List<dynamic> _tasks = const [];
  List<dynamic> _reminders = const [];
  List<dynamic> _triggeredReminders = const [];
  List<dynamic> _jobs = const [];
  List<dynamic> _auditLogs = const [];
  List<dynamic> _skills = const [];
  List<dynamic> _recallEvents = const [];
  Map<String, dynamic> _tracesSummary = const {};
  bool _loading = false;
  String? _error;
  String? _notice;

  @override
  void initState() {
    super.initState();
    _loadAll();
  }

  @override
  void dispose() {
    _quickRemCtrl.dispose();
    _memSearchCtrl.dispose();
    _recallSearchCtrl.dispose();
    super.dispose();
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
        widget.client.listMemories(keyword: _memSearchCtrl.text),
        widget.client.listProjects(),
        widget.client.listTasks(),
        widget.client.listRemindersPayload(),
        widget.client.listJobs(),
        widget.client.listAuditLogs(),
        widget.client.listSkills().catchError((_) => const <dynamic>[]),
        widget.client.searchRecall(query: _recallSearchCtrl.text).catchError((_) => const <dynamic>[]),
        widget.client.getRecentTraces(limit: 40).catchError((_) => const <String, dynamic>{}),
      ]);
      if (!mounted) return;
      final remPayload = results[3] as Map<String, dynamic>;
      final pend = (remPayload['reminders'] as List<dynamic>?) ?? const [];
      final trig = (remPayload['triggered'] as List<dynamic>?) ?? const [];
      setState(() {
        _memories = results[0] as List<dynamic>;
        _projects = results[1] as List<dynamic>;
        _tasks = results[2] as List<dynamic>;
        _reminders = pend;
        _triggeredReminders = trig;
        _jobs = results[4] as List<dynamic>;
        _auditLogs = results[5] as List<dynamic>;
        _skills = results[6] as List<dynamic>;
        _recallEvents = results[7] as List<dynamic>;
        _tracesSummary = results[8] as Map<String, dynamic>;
      });
      widget.onUnreadRemindersChanged?.call(trig.length);
    } catch (e) {
      if (!mounted) return;
      setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _safeAction(Future<dynamic> Function() action, {String? okMessage}) async {
    try {
      await action();
      if (mounted && okMessage != null) {
        setState(() => _notice = okMessage);
      }
      await _loadAll();
    } catch (e) {
      if (!mounted) return;
      setState(() => _error = e.toString());
    }
  }

  Future<void> _showAddOrEditMemoryDialog({Map<String, dynamic>? existing}) async {
    final contentCtrl = TextEditingController(text: (existing?['content'] ?? '').toString());
    var category = (existing?['category'] ?? 'preference').toString();
    final isEdit = existing != null;
    final saved = await showDialog<bool>(
      context: context,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setLocal) => AlertDialog(
          title: Text(isEdit ? 'Edit Memory' : 'Add Memory'),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              if (!isEdit)
                DropdownButtonFormField<String>(
                  initialValue: category,
                  decoration: const InputDecoration(labelText: 'Category'),
                  items: const [
                    DropdownMenuItem(value: 'preference', child: Text('Preference')),
                    DropdownMenuItem(value: 'background', child: Text('Background')),
                    DropdownMenuItem(value: 'skill', child: Text('Skill')),
                    DropdownMenuItem(value: 'long_term_goal', child: Text('Long-term Goal')),
                    DropdownMenuItem(value: 'interest', child: Text('Interest')),
                  ],
                  onChanged: (v) {
                    if (v != null) setLocal(() => category = v);
                  },
                ),
              const SizedBox(height: 10),
              TextField(
                controller: contentCtrl,
                maxLines: 3,
                autofocus: true,
                decoration: const InputDecoration(
                  labelText: 'What should Brady remember?',
                  border: OutlineInputBorder(),
                ),
              ),
            ],
          ),
          actions: [
            TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
            FilledButton(onPressed: () => Navigator.pop(ctx, true), child: Text(isEdit ? 'Save' : 'Add')),
          ],
        ),
      ),
    );
    final txt = contentCtrl.text.trim();
    contentCtrl.dispose();
    if (saved != true || txt.isEmpty) return;
    if (isEdit) {
      await _safeAction(
        () => widget.client.updateMemory(existing['id'] as int, txt),
        okMessage: 'Memory updated.',
      );
    } else {
      await _safeAction(
        () => widget.client.createMemory(category: category, content: txt),
        okMessage: 'Memory saved.',
      );
    }
  }

  Future<void> _quickAddReminder(int minutes) async {
    final text = _quickRemCtrl.text.trim();
    if (text.isEmpty) return;
    _quickRemCtrl.clear();
    await _safeAction(
      () => widget.client.createReminder(title: text, minutesFromNow: minutes),
    );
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
                child: Text('Memory, Reminders & Audit', style: Theme.of(context).textTheme.titleMedium),
              ),
              if (_triggeredReminders.isNotEmpty)
                TextButton.icon(
                  onPressed: () => _safeAction(() => widget.client.ackAllReminders()),
                  icon: const Icon(Icons.done_all, size: 16),
                  label: Text('Clear ${_triggeredReminders.length} due'),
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
          if (_notice != null)
            Card(
              child: ListTile(
                dense: true,
                leading: const Icon(Icons.check_circle_outline, size: 18),
                title: Text(_notice!),
                trailing: IconButton(
                  icon: const Icon(Icons.close, size: 16),
                  onPressed: () => setState(() => _notice = null),
                ),
              ),
            ),
          if (_triggeredReminders.isNotEmpty)
            Card(
              color: const Color(0xFFEF4444).withValues(alpha: 0.14),
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(14),
                side: BorderSide(color: const Color(0xFFEF4444).withValues(alpha: 0.45)),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Padding(
                    padding: const EdgeInsets.fromLTRB(14, 10, 14, 4),
                    child: Text(
                      'Due Reminders (${_triggeredReminders.length})',
                      style: const TextStyle(fontWeight: FontWeight.w700, color: Color(0xFFEF4444)),
                    ),
                  ),
                  for (final raw in _triggeredReminders)
                    Builder(builder: (context) {
                      final r = raw as Map<String, dynamic>;
                      final rid = r['id'] as int;
                      return ListTile(
                        leading: const Icon(Icons.notifications_active, color: Color(0xFFEF4444)),
                        title: Text((r['title'] ?? '').toString()),
                        subtitle: Text('Triggered: ${r['triggered_at'] ?? r['remind_at'] ?? ''}'),
                        trailing: Wrap(
                          spacing: 4,
                          children: [
                            TextButton(
                              onPressed: () => _safeAction(() => widget.client.snoozeReminder(rid, minutes: 10)),
                              child: const Text('Snooze'),
                            ),
                            FilledButton.tonal(
                              onPressed: () => _safeAction(() => widget.client.ackReminder(rid)),
                              child: const Text('Done'),
                            ),
                          ],
                        ),
                      );
                    }),
                ],
              ),
            ),
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 6),
            child: LayoutBuilder(
              builder: (context, constraints) {
                final field = TextField(
                  controller: _quickRemCtrl,
                  decoration: const InputDecoration(
                    isDense: true,
                    hintText: 'Quick reminder...',
                    prefixIcon: Icon(Icons.add_alarm, size: 18),
                  ),
                  onSubmitted: (_) => _quickAddReminder(15),
                );
                final chips = Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    for (final pair in const [('5m', 5), ('15m', 15), ('1h', 60)])
                      Padding(
                        padding: const EdgeInsets.only(left: 4),
                        child: OutlinedButton(
                          style: OutlinedButton.styleFrom(
                            visualDensity: VisualDensity.compact,
                            minimumSize: const Size(0, 34),
                            padding: const EdgeInsets.symmetric(horizontal: 9),
                          ),
                          onPressed: () => _quickAddReminder(pair.$2),
                          child: Text(pair.$1),
                        ),
                      ),
                  ],
                );
                if (constraints.maxWidth < 420) {
                  return Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      field,
                      const SizedBox(height: 6),
                      Align(alignment: Alignment.centerRight, child: chips),
                    ],
                  );
                }
                return Row(
                  children: [
                    Expanded(child: field),
                    const SizedBox(width: 6),
                    chips,
                  ],
                );
              },
            ),
          ),
          _buildSection(
            title: 'Active Projects (${_projects.length})',
            items: _projects,
            tileBuilder: (p) => ListTile(
              leading: const Icon(Icons.folder_outlined),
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
            title: 'Upcoming Reminders (${_reminders.length})',
            items: _reminders,
            tileBuilder: (r) => ListTile(
              leading: const Icon(Icons.alarm_outlined),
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
              leading: const Icon(Icons.history_outlined),
              title: Text('#${j['id']} [${j['status']}] ${j['prompt']}'),
              subtitle: Text((j['result_text'] ?? j['error_text'] ?? '').toString()),
            ),
          ),
          ExpansionTile(
            initiallyExpanded: true,
            title: Text('Saved Memories (${_memories.length})'),
            trailing: IconButton(
              tooltip: 'Add memory',
              icon: const Icon(Icons.add_circle_outline),
              onPressed: () => _showAddOrEditMemoryDialog(),
            ),
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
                child: Row(
                  children: [
                    Expanded(
                      child: TextField(
                        controller: _memSearchCtrl,
                        decoration: const InputDecoration(
                          isDense: true,
                          hintText: 'Search memories (FTS5 BM25)...',
                          prefixIcon: Icon(Icons.search, size: 18),
                        ),
                        onSubmitted: (_) => _loadAll(),
                      ),
                    ),
                    IconButton(
                      tooltip: 'Search memories',
                      icon: const Icon(Icons.arrow_forward, size: 18),
                      onPressed: _loadAll,
                    ),
                  ],
                ),
              ),
              if (_memories.isEmpty)
                const ListTile(title: Text('No matching memories yet'))
              else
                for (final raw in _memories)
                  Builder(builder: (context) {
                    final m = raw as Map<String, dynamic>;
                    return ListTile(
                      leading: const Icon(Icons.psychology_outlined),
                      title: Text((m['content'] ?? '').toString()),
                      subtitle: Text(
                        '${m['category'] ?? 'general'} • ${m['search_mode'] ?? m['status'] ?? 'active'}',
                      ),
                      trailing: Wrap(
                        spacing: 2,
                        children: [
                          IconButton(
                            tooltip: 'Edit memory',
                            icon: const Icon(Icons.edit_outlined, size: 19),
                            onPressed: () => _showAddOrEditMemoryDialog(existing: m),
                          ),
                          IconButton(
                            tooltip: 'Forget memory',
                            icon: const Icon(Icons.delete_outline, size: 19),
                            onPressed: () => _safeAction(
                              () => widget.client.deleteMemory(m['id'] as int),
                              okMessage: 'Memory deleted.',
                            ),
                          ),
                        ],
                      ),
                    );
                  }),
            ],
          ),
          _buildSection(
            title: 'Crystallized Skills (${_skills.length})',
            items: _skills,
            tileBuilder: (s) => ListTile(
              leading: const Icon(Icons.bolt_outlined),
              title: Text((s['name'] ?? '').toString()),
              subtitle: Text(
                '${(s['steps'] as List?)?.length ?? 0} steps • used ${s['use_count'] ?? 0}x (${s['success_count'] ?? 0} ok)',
              ),
              trailing: Wrap(
                spacing: 2,
                children: [
                  IconButton(
                    tooltip: 'Run skill (0 LLM tokens)',
                    icon: const Icon(Icons.play_arrow_outlined),
                    onPressed: () => _safeAction(
                      () => widget.client.runSkill(s['id']),
                      okMessage: 'Triggered skill "${s['name']}".',
                    ),
                  ),
                  IconButton(
                    tooltip: 'Delete skill',
                    icon: const Icon(Icons.delete_outline),
                    onPressed: () => _safeAction(
                      () => widget.client.deleteSkill(s['id']),
                      okMessage: 'Skill deleted.',
                    ),
                  ),
                ],
              ),
            ),
          ),
          ExpansionTile(
            initiallyExpanded: false,
            title: Text('Work Timeline / Recall Lite (${_recallEvents.length})'),
            trailing: _recallEvents.isEmpty
                ? null
                : IconButton(
                    tooltip: 'Clear work timeline',
                    icon: const Icon(Icons.cleaning_services_outlined, size: 18),
                    onPressed: () => _safeAction(
                      () => widget.client.clearRecall(),
                      okMessage: 'Timeline cleared.',
                    ),
                  ),
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
                child: Row(
                  children: [
                    Expanded(
                      child: TextField(
                        controller: _recallSearchCtrl,
                        decoration: const InputDecoration(
                          isDense: true,
                          hintText: 'Search apps, titles, or actions...',
                          prefixIcon: Icon(Icons.history, size: 18),
                        ),
                        onSubmitted: (_) => _loadAll(),
                      ),
                    ),
                    IconButton(
                      tooltip: 'Search timeline',
                      icon: const Icon(Icons.search, size: 18),
                      onPressed: _loadAll,
                    ),
                  ],
                ),
              ),
              if (_recallEvents.isEmpty)
                const ListTile(title: Text('No non-sensitive timeline events recorded yet'))
              else
                for (final raw in _recallEvents)
                  Builder(builder: (context) {
                    final e = raw as Map<String, dynamic>;
                    return ListTile(
                      dense: true,
                      leading: const Icon(Icons.timeline_outlined, size: 18),
                      title: Text((e['action_summary'] ?? e['window_title'] ?? '').toString()),
                      subtitle: Text('${e['app_name'] ?? ''} • ${e['recorded_at'] ?? ''}'),
                    );
                  }),
            ],
          ),
          ExpansionTile(
            initiallyExpanded: false,
            title: Text('Flight Recorder & Traces (${_tracesSummary['count'] ?? _auditLogs.length})'),
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
                child: Wrap(
                  spacing: 8,
                  runSpacing: 6,
                  children: [
                    Chip(label: Text('Avg ${_tracesSummary['avg_duration_ms'] ?? 0}ms')),
                    Chip(label: Text('P95 ${_tracesSummary['p95_duration_ms'] ?? 0}ms')),
                    Chip(label: Text('Errors ${_tracesSummary['error_count'] ?? 0}')),
                    Chip(label: Text('Loops blocked ${_tracesSummary['loop_blocked_count'] ?? 0}')),
                    Chip(label: Text('Approvals ${_tracesSummary['approval_count'] ?? 0}')),
                  ],
                ),
              ),
              if ((_tracesSummary['task_state'] as Map?)?['active_goal'] != null &&
                  (_tracesSummary['task_state'] as Map)['active_goal'].toString().isNotEmpty)
                ListTile(
                  dense: true,
                  leading: const Icon(Icons.flag_outlined, size: 18),
                  title: Text('Active Goal: ${(_tracesSummary['task_state'] as Map)['active_goal']}'),
                ),
              for (final raw in _auditLogs.take(25))
                Builder(builder: (context) {
                  final a = raw as Map<String, dynamic>;
                  final ms = a['duration_ms'];
                  return ListTile(
                    dense: true,
                    leading: const Icon(Icons.shield_outlined, size: 18),
                    title: Text('${a['tool_name']} → ${a['decision']}${ms != null ? ' (${ms is num ? ms.toStringAsFixed(0) : ms}ms)' : ''}'),
                    subtitle: Text('${a['risk_tier']} • ${a['outcome_summary'] ?? ''}'),
                  );
                }),
            ],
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
