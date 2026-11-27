import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import '../../../core/theme/app_theme.dart';
import '../../../core/theme/tokens.dart';
import '../../../models/isolation.dart';
import '../../../providers/isolation_provider.dart';
import '../../../providers/projects_provider.dart';
import 'run_scan_button.dart';

/// Isolation lifecycle controls for a project card (Phase 3 / 3.5).
///
/// Starting isolation returns a background job id (202) — this widget polls
/// `GET /api/jobs/{id}` until the job reaches a terminal state, showing the
/// real reported stage rather than a fake progress bar (RULES.md §6).
class IsolationControls extends ConsumerStatefulWidget {
  final String projectId;
  final bool isolationReady;

  const IsolationControls({
    super.key,
    required this.projectId,
    required this.isolationReady,
  });

  @override
  ConsumerState<IsolationControls> createState() => _IsolationControlsState();
}

class _IsolationControlsState extends ConsumerState<IsolationControls> {
  bool _busy = false;
  String? _stage;
  String? _error;
  Timer? _pollTimer;

  @override
  void dispose() {
    _pollTimer?.cancel();
    super.dispose();
  }

  Future<void> _openEnvDialog(List<Map<String, dynamic>> suggestions) async {
    final svc = ref.read(projectsServiceProvider);
    final projJson = await svc.getProjectJson(widget.projectId);
    final current = (projJson['env_vars'] as Map?)?.map(
          (k, v) => MapEntry(k.toString(), v.toString()),
        ) ??
        <String, String>{};
    if (!mounted) return;
    final entries = current.entries
        .map((e) => (
              TextEditingController(text: e.key),
              TextEditingController(text: e.value),
            ))
        .toList();
    if (entries.isEmpty && suggestions.isNotEmpty) {
      for (final s in suggestions) {
        entries.add((
          TextEditingController(text: (s['name'] ?? '').toString()),
          TextEditingController(text: (s['suggested_value'] ?? '').toString()),
        ));
      }
    }
    final saved = await showDialog<Map<String, String>>(
      context: context,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setDlgState) => AlertDialog(
          title: const Text('Project Environment Variables'),
          content: SizedBox(
            width: 460,
            child: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    'Passed only to this project\'s isolated container (never host env).',
                    style: Theme.of(ctx).textTheme.bodySmall,
                  ),
                  const SizedBox(height: ClairSpacing.md),
                  for (var i = 0; i < entries.length; i++)
                    Padding(
                      padding: const EdgeInsets.only(bottom: ClairSpacing.sm),
                      child: Row(
                        children: [
                          Expanded(
                            child: TextField(
                              controller: entries[i].$1,
                              decoration: const InputDecoration(
                                labelText: 'KEY',
                                isDense: true,
                              ),
                            ),
                          ),
                          const SizedBox(width: ClairSpacing.sm),
                          Expanded(
                            child: TextField(
                              controller: entries[i].$2,
                              decoration: const InputDecoration(
                                labelText: 'VALUE',
                                isDense: true,
                              ),
                            ),
                          ),
                          IconButton(
                            onPressed: () => setDlgState(() => entries.removeAt(i)),
                            icon: const Icon(Icons.close, size: 16),
                          ),
                        ],
                      ),
                    ),
                  TextButton.icon(
                    onPressed: () => setDlgState(() => entries.add((
                          TextEditingController(),
                          TextEditingController(),
                        ))),
                    icon: const Icon(Icons.add, size: 16),
                    label: const Text('Add variable'),
                  ),
                ],
              ),
            ),
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(ctx).pop(),
              child: const Text('Cancel'),
            ),
            FilledButton(
              onPressed: () {
                final map = <String, String>{};
                for (final (k, v) in entries) {
                  final key = k.text.trim();
                  if (key.isNotEmpty) map[key] = v.text;
                }
                Navigator.of(ctx).pop(map);
              },
              child: const Text('Save'),
            ),
          ],
        ),
      ),
    );
    if (saved != null) {
      await svc.updateEnvVars(widget.projectId, saved);
      ref.invalidate(projectsProvider);
      ref.invalidate(isolationStatusProvider(widget.projectId));
    }
  }

  Future<void> _applySuggestionAndRetry(String name, String value) async {
    final svc = ref.read(projectsServiceProvider);
    final projJson = await svc.getProjectJson(widget.projectId);
    final current = (projJson['env_vars'] as Map?)?.map(
          (k, v) => MapEntry(k.toString(), v.toString()),
        ) ??
        <String, String>{};
    current[name] = value;
    await svc.updateEnvVars(widget.projectId, current);
    await _startIsolation();
  }

  Future<void> _startIsolation() async {
    setState(() {
      _busy = true;
      _error = null;
      _stage = 'queued';
    });

    final service = ref.read(isolationServiceProvider);
    try {
      final jobId = await service.startIsolation(widget.projectId);
      await _pollJob(jobId);
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) {
        setState(() {
          _busy = false;
          _stage = null;
        });
        ref.invalidate(isolationStatusProvider(widget.projectId));
      }
    }
  }

  /// Poll the background job until terminal. Building an image can take up to
  /// the configured build timeout, so this polls patiently rather than
  /// assuming a duration.
  Future<void> _pollJob(String jobId) async {
    final service = ref.read(isolationServiceProvider);
    const interval = Duration(seconds: 2);
    // Must outlast the backend's own build timeout (DOCKER_BUILD_TIMEOUT,
    // default 600s), otherwise the UI reports a timeout while the build is
    // still legitimately running and the two disagree about what happened.
    const maxAttempts = 360; // ~12 minutes ceiling

    for (var i = 0; i < maxAttempts; i++) {
      await Future<void>.delayed(interval);
      if (!mounted) return;

      final job = await service.getJob(jobId);
      if (mounted) setState(() => _stage = job.stage);

      if (job.isTerminal) {
        if (!job.succeeded && mounted) {
          setState(() => _error = job.error ?? 'Isolation ${job.status}.');
        }
        return;
      }
    }
    if (mounted) setState(() => _error = 'Timed out waiting for isolation job.');
  }

  Future<void> _runAction(Future<void> Function() action) async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await action();
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) {
        setState(() => _busy = false);
        ref.invalidate(isolationStatusProvider(widget.projectId));
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final statusAsync = ref.watch(isolationStatusProvider(widget.projectId));
    final service = ref.read(isolationServiceProvider);

    final tokens = context.tokens;
    return statusAsync.when(
      loading: () => const _StatusLine(text: 'Checking isolation status…'),
      error: (err, _) => _StatusLine(text: 'Status unavailable', color: tokens.warning),
      data: (status) {
        final state = status.state;
        return Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Wrap(
              alignment: WrapAlignment.spaceBetween,
              crossAxisAlignment: WrapCrossAlignment.center,
              spacing: ClairSpacing.md,
              runSpacing: ClairSpacing.xs,
              children: [
                Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(state.icon, size: 14, color: state.color(tokens)),
                    const SizedBox(width: ClairSpacing.xs + 2),
                    Text(
                      state.label,
                      style: Theme.of(context).textTheme.labelMedium?.copyWith(color: state.color(tokens)),
                    ),
                    if (_busy) ...[
                      const SizedBox(width: ClairSpacing.md),
                      const SizedBox(
                        width: 12,
                        height: 12,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      ),
                      const SizedBox(width: ClairSpacing.sm),
                      Text(
                        _stage ?? 'working…',
                        style: Theme.of(context).textTheme.labelSmall,
                      ),
                    ],
                  ],
                ),
                Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (!_busy && state.canIsolate && widget.isolationReady) ...[
                      OutlinedButton.icon(
                        onPressed: () => _openEnvDialog(status.suggestedEnvVars),
                        icon: const Icon(Icons.tune, size: 15),
                        label: const Text('Environment'),
                      ),
                      const SizedBox(width: ClairSpacing.sm),
                      FilledButton.icon(
                        onPressed: _startIsolation,
                        icon: const Icon(Icons.play_arrow, size: 15),
                        label: const Text('Isolate'),
                      ),
                    ],
                    if (!_busy && state.canStop) ...[
                      OutlinedButton.icon(
                        onPressed: () => _runAction(() => service.stop(widget.projectId)),
                        icon: const Icon(Icons.stop, size: 15),
                        label: const Text('Stop'),
                      ),
                      const SizedBox(width: ClairSpacing.sm),
                      OutlinedButton.icon(
                        onPressed: () => _runAction(() => service.cleanup(widget.projectId)),
                        icon: const Icon(Icons.delete_outline, size: 15),
                        label: const Text('Clean up'),
                      ),
                    ],
                  ],
                ),
              ],
            ),
            if (status.containerName != null && state.canStop) ...[
              const SizedBox(height: 6),
              Text(
                'Container: ${status.containerName}',
                style: AppTheme.monoStyle(fontSize: ClairTypography.caption, color: tokens.textMuted),
              ),
            ],
            const SizedBox(height: ClairSpacing.md),
            RunScanButton(
              projectId: widget.projectId,
              enabled: !_busy && state.canStop,
            ),
            if (status.isolationFixHint != null || status.isolationFailureClass != null) ...[
              const SizedBox(height: ClairSpacing.sm),
              Container(
                padding: ClairInsets.allSm,
                decoration: BoxDecoration(
                  color: tokens.warning.withValues(alpha: 0.08),
                  borderRadius: BorderRadius.circular(ClairRadius.sm),
                  border: Border.all(color: tokens.warning.withValues(alpha: 0.3)),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    if (status.isolationFailureClass != null)
                      Text(
                        'Failure type: ${status.isolationFailureClass}',
                        style: Theme.of(context).textTheme.labelSmall?.copyWith(
                              color: tokens.warning,
                              fontWeight: FontWeight.w600,
                            ),
                      ),
                    if (status.isolationFixHint != null)
                      Text(
                        status.isolationFixHint!,
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                  ],
                ),
              ),
            ],
            if (status.suggestedEnvVars.isNotEmpty && state == IsolationState.importFailed) ...[
              const SizedBox(height: ClairSpacing.sm),
              Wrap(
                spacing: ClairSpacing.sm,
                runSpacing: ClairSpacing.xs,
                children: [
                  for (final s in status.suggestedEnvVars)
                    if ((s['suggested_value'] ?? '').toString().isNotEmpty)
                      FilledButton.tonalIcon(
                        onPressed: _busy
                            ? null
                            : () => _applySuggestionAndRetry(
                                  s['name'].toString(),
                                  s['suggested_value'].toString(),
                                ),
                        icon: const Icon(Icons.add_circle_outline, size: 14),
                        label: Text('Add ${s['name']}=${s['suggested_value']} & retry'),
                      )
                    else
                      OutlinedButton.icon(
                        onPressed: _busy ? null : () => _openEnvDialog(status.suggestedEnvVars),
                        icon: const Icon(Icons.add, size: 14),
                        label: Text('Set ${s['name']}'),
                      ),
                ],
              ),
            ],
            if (status.isolationError != null && _error == null) ...[
              const SizedBox(height: ClairSpacing.sm),
              _ErrorBox(message: status.isolationError!),
            ],
            if (_error != null) ...[
              const SizedBox(height: 6),
              _ErrorBox(message: _error!),
            ],
          ],
        );
      },
    );
  }
}

class _StatusLine extends StatelessWidget {
  final String text;
  final Color? color;
  const _StatusLine({required this.text, this.color});

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    return Text(
      text,
      style: Theme.of(context)
          .textTheme
          .labelMedium
          ?.copyWith(color: color ?? tokens.textMuted),
    );
  }
}

/// Renders an isolation failure so the cause is readable at a glance.
///
/// The backend returns a headline, an optional "Likely cause:" diagnosis, and
/// the tail of the build log. Showing all three as one undifferentiated block
/// of red monospace buries the only part that matters, so they are split:
/// headline and diagnosis stay visible, the raw log is collapsed behind a
/// toggle and scrolls within a bounded height.
class _ErrorBox extends StatefulWidget {
  final String message;
  const _ErrorBox({required this.message});

  @override
  State<_ErrorBox> createState() => _ErrorBoxState();
}

class _ErrorBoxState extends State<_ErrorBox> {
  bool _expanded = false;
  bool _copied = false;

  /// Split the backend message into headline / diagnosis / raw log.
  (String, String?, String?) _parse() {
    final text = widget.message;

    String? diagnosis;
    final causeIndex = text.indexOf('Likely cause:');
    final outputIndex = text.indexOf('Build output');

    if (causeIndex != -1) {
      final end = outputIndex > causeIndex ? outputIndex : text.length;
      diagnosis = text
          .substring(causeIndex + 'Likely cause:'.length, end)
          .trim();
    }

    String? log;
    if (outputIndex != -1) {
      final newline = text.indexOf('\n', outputIndex);
      if (newline != -1) log = text.substring(newline + 1).trim();
    }

    final headlineEnd = [
      causeIndex,
      outputIndex,
      text.length,
    ].where((i) => i > 0).reduce((a, b) => a < b ? a : b);
    final headline = text.substring(0, headlineEnd).trim();

    return (headline, diagnosis, log);
  }

  Future<void> _copy() async {
    await Clipboard.setData(ClipboardData(text: widget.message));
    if (!mounted) return;
    setState(() => _copied = true);
    await Future<void>.delayed(const Duration(seconds: 2));
    if (mounted) setState(() => _copied = false);
  }

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final (headline, diagnosis, log) = _parse();

    return Container(
      width: double.infinity,
      padding: const EdgeInsets.all(ClairSpacing.md),
      decoration: BoxDecoration(
        color: tokens.critical.withValues(alpha: 0.07),
        borderRadius: BorderRadius.circular(ClairRadius.sm),
        border: Border.all(color: tokens.critical.withValues(alpha: 0.3)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(Icons.error_outline,
                  size: 15, color: tokens.critical),
              const SizedBox(width: ClairSpacing.sm),
              Expanded(
                child: Text(
                  headline.isEmpty ? 'Isolation failed' : headline,
                  style: Theme.of(context).textTheme.bodySmall?.copyWith(
                        color: tokens.critical,
                        fontWeight: FontWeight.w600,
                      ),
                ),
              ),
              InkWell(
                onTap: _copy,
                borderRadius: BorderRadius.circular(ClairRadius.sm / 2),
                child: Padding(
                  padding: ClairInsets.x6Y2,
                  child: Text(
                    _copied ? 'Copied' : 'Copy',
                    style: Theme.of(context).textTheme.labelSmall?.copyWith(
                          color: _copied
                              ? tokens.success
                              : tokens.textSecondary,
                        ),
                  ),
                ),
              ),
            ],
          ),

          // The actionable part — what to actually do about it.
          if (diagnosis != null) ...[
            const SizedBox(height: ClairSpacing.md - 2),
            Container(
              width: double.infinity,
              padding: ClairInsets.compactCard,
              decoration: BoxDecoration(
                color: tokens.warning.withValues(alpha: 0.10),
                borderRadius: BorderRadius.circular(ClairRadius.sm),
                border: Border.all(
                  color: tokens.warning.withValues(alpha: 0.35),
                ),
              ),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Icon(Icons.lightbulb_outline,
                      size: 14, color: tokens.warning),
                  const SizedBox(width: ClairSpacing.sm),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          'Likely cause',
                          style:
                              Theme.of(context).textTheme.labelSmall?.copyWith(
                                    color: tokens.warning,
                                    fontWeight: FontWeight.w700,
                                  ),
                        ),
                        const SizedBox(height: 3),
                        Text(
                          diagnosis,
                          style: Theme.of(context).textTheme.bodySmall,
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ],

          if (log != null && log.isNotEmpty) ...[
            const SizedBox(height: ClairSpacing.sm),
            InkWell(
              onTap: () => setState(() => _expanded = !_expanded),
              borderRadius: BorderRadius.circular(ClairRadius.sm / 2),
              child: Padding(
                padding: const EdgeInsets.symmetric(vertical: ClairSpacing.xs),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(
                      _expanded ? Icons.expand_less : Icons.expand_more,
                      size: 16,
                      color: tokens.textSecondary,
                    ),
                    const SizedBox(width: ClairSpacing.xs),
                    Text(
                      _expanded ? 'Hide build log' : 'Show build log',
                      style: Theme.of(context).textTheme.labelSmall,
                    ),
                  ],
                ),
              ),
            ),
            if (_expanded)
              Container(
                width: double.infinity,
                constraints: const BoxConstraints(maxHeight: 260),
                padding: ClairInsets.compactCard,
                decoration: BoxDecoration(
                  color: tokens.bg,
                  borderRadius: BorderRadius.circular(ClairRadius.sm),
                  border: Border.all(color: tokens.border),
                ),
                child: SingleChildScrollView(
                  child: SingleChildScrollView(
                    scrollDirection: Axis.horizontal,
                    child: Text(
                      log,
                      style: AppTheme.monoStyle(
                        fontSize: ClairTypography.caption,
                        color: tokens.textSecondary,
                      ),
                      softWrap: false,
                    ),
                  ),
                ),
              ),
          ],
        ],
      ),
    );
  }
}
