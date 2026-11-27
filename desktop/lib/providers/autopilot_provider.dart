import 'dart:async';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import '../models/project.dart';
import 'projects_provider.dart';

class AutopilotState {
  final String? pipelineId;
  final ProjectRecord? project;
  final String status; // idle | starting | running | completed | failed | cancelled
  final Map<String, dynamic> stages;
  final DateTime? startedAt;
  final DateTime now;
  final String? error;
  final String? fixHint;
  final String? scanId;
  final bool minimised;

  const AutopilotState({
    this.pipelineId,
    this.project,
    this.status = 'idle',
    this.stages = const {},
    this.startedAt,
    required this.now,
    this.error,
    this.fixHint,
    this.scanId,
    this.minimised = false,
  });

  bool get isActive => status == 'starting' || status == 'running';

  int get totalElapsedSeconds {
    DateTime? anchor = startedAt;
    if (anchor == null) {
      for (final v in stages.values) {
        if (v is Map && v['started_at'] is String) {
          final parsed = DateTime.tryParse(v['started_at'] as String);
          if (parsed != null && (anchor == null || parsed.isBefore(anchor))) {
            anchor = parsed;
          }
        }
      }
    }
    if (anchor == null) return 0;
    final diff = now.toUtc().difference(anchor.toUtc()).inSeconds;
    return diff < 0 ? 0 : diff;
  }

  String get activeStageLabel {
    for (final entry in const [
      ('import', 'Import'),
      ('isolate', 'Isolate'),
      ('scan', 'Scan'),
      ('report', 'Report'),
    ]) {
      final st = stages[entry.$1];
      if (st is Map && st['status'] == 'running') {
        return entry.$2;
      }
    }
    if (status == 'completed') return 'Completed';
    if (status == 'failed') return 'Failed';
    if (status == 'cancelled') return 'Cancelled';
    return 'Starting';
  }

  String? stageElapsedLabel(String key) {
    final st = stages[key];
    if (st is! Map) return null;
    if (st['elapsed_s'] != null) {
      return '${st['elapsed_s']}s';
    }
    if (st['status'] == 'running' && st['started_at'] is String) {
      final started = DateTime.tryParse(st['started_at'] as String);
      if (started != null) {
        final sec = now.toUtc().difference(started.toUtc()).inSeconds;
        return '${sec < 0 ? 0 : sec}s';
      }
      return '0s';
    }
    return null;
  }

  AutopilotState copyWith({
    String? pipelineId,
    ProjectRecord? project,
    String? status,
    Map<String, dynamic>? stages,
    DateTime? startedAt,
    DateTime? now,
    String? error,
    String? fixHint,
    String? scanId,
    bool? minimised,
  }) {
    return AutopilotState(
      pipelineId: pipelineId ?? this.pipelineId,
      project: project ?? this.project,
      status: status ?? this.status,
      stages: stages ?? this.stages,
      startedAt: startedAt ?? this.startedAt,
      now: now ?? this.now,
      error: error ?? this.error,
      fixHint: fixHint ?? this.fixHint,
      scanId: scanId ?? this.scanId,
      minimised: minimised ?? this.minimised,
    );
  }
}

final autopilotProvider = NotifierProvider<AutopilotNotifier, AutopilotState>(() {
  return AutopilotNotifier();
});

class AutopilotNotifier extends Notifier<AutopilotState> {
  Timer? _timer;

  static Map<String, dynamic> _defaultStages() => {
        'import': {'status': 'completed', 'line': 'Project source verified'},
        'isolate': {
          'status': 'pending',
          'line': 'Building a sealed copy of your app so we can test it safely',
        },
        'scan': {
          'status': 'pending',
          'line': 'Autonomous security scan: Builder -> Attacker -> Evaluator -> Fixer -> Verifier',
        },
        'report': {
          'status': 'pending',
          'line': 'Generating HTML, Markdown, JSON and SARIF report',
        },
      };

  @override
  AutopilotState build() {
    ref.onDispose(() {
      _timer?.cancel();
      _timer = null;
    });
    return AutopilotState(now: DateTime.now().toUtc(), stages: _defaultStages());
  }

  Future<void> startForProject(ProjectRecord project) async {
    _timer?.cancel();
    final startNow = DateTime.now().toUtc();
    state = AutopilotState(
      project: project,
      status: 'starting',
      stages: _defaultStages(),
      startedAt: startNow,
      now: startNow,
      minimised: false,
    );

    final service = ref.read(projectsServiceProvider);
    try {
      final res = await service.startPipeline(projectId: project.id);
      final pid = res['pipeline_id'] as String?;
      final createdAt = res['created_at'] is String
          ? DateTime.tryParse(res['created_at'] as String)
          : null;
      state = state.copyWith(
        pipelineId: pid,
        status: res['status'] as String? ?? 'running',
        startedAt: createdAt ?? state.startedAt,
        now: DateTime.now().toUtc(),
      );
      _startPolling();
    } catch (e) {
      state = state.copyWith(
        status: 'failed',
        error: e.toString(),
        now: DateTime.now().toUtc(),
      );
    }
  }

  void _startPolling() {
    _timer?.cancel();
    final service = ref.read(projectsServiceProvider);
    _timer = Timer.periodic(const Duration(seconds: 1), (_) async {
      state = state.copyWith(now: DateTime.now().toUtc());
      final pid = state.pipelineId;
      if (pid == null) return;
      try {
        final p = await service.getPipeline(pid);
        final nextStatus = p['status'] as String? ?? 'running';
        final nextStages = p['stages'] is Map
            ? Map<String, dynamic>.from(p['stages'] as Map)
            : state.stages;
        final createdAt = p['created_at'] is String
            ? DateTime.tryParse(p['created_at'] as String)
            : null;
        state = state.copyWith(
          status: nextStatus,
          stages: nextStages,
          startedAt: createdAt ?? state.startedAt,
          now: DateTime.now().toUtc(),
          error: p['error'] as String?,
          fixHint: p['fix_hint'] as String?,
          scanId: p['scan_id'] as String?,
        );
        if (nextStatus == 'completed' ||
            nextStatus == 'failed' ||
            nextStatus == 'cancelled') {
          _timer?.cancel();
        }
      } catch (_) {}
    });
  }

  void minimise() {
    state = state.copyWith(minimised: true);
  }

  void restore() {
    state = state.copyWith(minimised: false);
  }

  Future<void> cancel() async {
    _timer?.cancel();
    final pid = state.pipelineId;
    if (pid != null) {
      try {
        await ref.read(projectsServiceProvider).cancelPipeline(pid);
      } catch (_) {}
    }
    state = state.copyWith(status: 'cancelled', minimised: false);
  }
}
