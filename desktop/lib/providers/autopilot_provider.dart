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

  /// Set when cancelling the pipeline failed on the server; never overwritten by polling.
  final String? cancelError;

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
    this.cancelError,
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

  /// Pass an explicit `null` to clear [pipelineId], [error], [fixHint], [scanId] or
  /// [cancelError]; omit the argument to keep the current value.
  AutopilotState copyWith({
    Object? pipelineId = _unset,
    ProjectRecord? project,
    String? status,
    Map<String, dynamic>? stages,
    DateTime? startedAt,
    DateTime? now,
    Object? error = _unset,
    Object? fixHint = _unset,
    Object? scanId = _unset,
    Object? cancelError = _unset,
    bool? minimised,
  }) {
    return AutopilotState(
      pipelineId: identical(pipelineId, _unset) ? this.pipelineId : pipelineId as String?,
      project: project ?? this.project,
      status: status ?? this.status,
      stages: stages ?? this.stages,
      startedAt: startedAt ?? this.startedAt,
      now: now ?? this.now,
      error: identical(error, _unset) ? this.error : error as String?,
      fixHint: identical(fixHint, _unset) ? this.fixHint : fixHint as String?,
      scanId: identical(scanId, _unset) ? this.scanId : scanId as String?,
      cancelError:
          identical(cancelError, _unset) ? this.cancelError : cancelError as String?,
      minimised: minimised ?? this.minimised,
    );
  }
}

const Object _unset = Object();

final autopilotProvider = NotifierProvider<AutopilotNotifier, AutopilotState>(() {
  return AutopilotNotifier();
});

class AutopilotNotifier extends Notifier<AutopilotState> {
  Timer? _timer;
  bool _disposed = false;

  /// Bumped whenever a run is (re)started or cancelled; responses that were requested
  /// under an older generation are discarded.
  int _generation = 0;
  int _pollSeq = 0;
  bool _pollInFlight = false;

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
    _disposed = false;
    ref.onDispose(() {
      _disposed = true;
      _generation++;
      _timer?.cancel();
      _timer = null;
    });
    return AutopilotState(now: DateTime.now().toUtc(), stages: _defaultStages());
  }

  Future<void> startForProject(ProjectRecord project) async {
    _timer?.cancel();
    final gen = ++_generation;
    _pollInFlight = false;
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
      // The notifier may have been disposed, restarted or cancelled while we awaited.
      if (_disposed || gen != _generation) return;
      final pid = res['pipeline_id'] as String?;
      if (state.status == 'cancelled') {
        // The user cancelled before the server answered: stop what just started.
        if (pid != null) {
          try {
            await service.cancelPipeline(pid);
          } catch (_) {}
        }
        return;
      }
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
      if (_disposed || gen != _generation) return;
      state = state.copyWith(
        status: 'failed',
        error: e.toString(),
        now: DateTime.now().toUtc(),
      );
    }
  }

  void _startPolling() {
    _timer?.cancel();
    _timer = Timer.periodic(const Duration(seconds: 1), (_) {
      unawaited(_tick());
    });
  }

  Future<void> _tick() async {
    if (_disposed) return;
    state = state.copyWith(now: DateTime.now().toUtc());
    // Never overlap slow requests: a stale response must not overwrite newer state.
    if (_pollInFlight) return;
    final pid = state.pipelineId;
    if (pid == null) return;

    final gen = _generation;
    final seq = ++_pollSeq;
    _pollInFlight = true;
    try {
      final p = await ref.read(projectsServiceProvider).getPipeline(pid);
      if (_disposed || gen != _generation || seq != _pollSeq) return;
      if (state.status == 'cancelled') return;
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
        // Explicit nulls clear a previous error / hint / scan id (server is the truth).
        error: p['error'] as String?,
        fixHint: p['fix_hint'] as String?,
        scanId: p['scan_id'] as String?,
      );
      if (nextStatus == 'completed' ||
          nextStatus == 'failed' ||
          nextStatus == 'cancelled') {
        _timer?.cancel();
      }
    } catch (_) {
      // Transient poll failure: keep the last known state and try again next tick.
    } finally {
      if (gen == _generation) _pollInFlight = false;
    }
  }

  void minimise() {
    state = state.copyWith(minimised: true);
  }

  void restore() {
    state = state.copyWith(minimised: false);
  }

  /// Cancels the pipeline. Returns true only when the server confirmed the cancel (or
  /// there was nothing to cancel yet); on failure the state stays as it was, polling
  /// continues and [AutopilotState.cancelError] explains what went wrong.
  Future<bool> cancel() async {
    final pid = state.pipelineId;
    if (pid != null) {
      try {
        await ref.read(projectsServiceProvider).cancelPipeline(pid);
      } catch (e) {
        if (!_disposed) {
          state = state.copyWith(cancelError: 'Could not cancel the pipeline: $e');
        }
        return false;
      }
    }
    if (_disposed) return true;
    _timer?.cancel();
    if (pid != null) _generation++;
    state = state.copyWith(status: 'cancelled', minimised: false, cancelError: null);
    return true;
  }
}
