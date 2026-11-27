import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import '../../../core/theme/tokens.dart';
import '../../../models/project.dart';
import '../../../providers/autopilot_provider.dart';
import '../../../ui/components/cs_stepper.dart';

class AutopilotDialog extends ConsumerStatefulWidget {
  final ProjectRecord project;

  const AutopilotDialog({super.key, required this.project});

  @override
  ConsumerState<AutopilotDialog> createState() => _AutopilotDialogState();
}

class _AutopilotDialogState extends ConsumerState<AutopilotDialog> {
  @override
  void initState() {
    super.initState();
    Future.microtask(() {
      if (!mounted) return;
      final current = ref.read(autopilotProvider);
      final sameProjectActive = current.project?.id == widget.project.id &&
          (current.isActive || current.pipelineId != null && current.minimised);
      if (sameProjectActive) {
        ref.read(autopilotProvider.notifier).restore();
      } else {
        ref.read(autopilotProvider.notifier).startForProject(widget.project);
      }
    });
  }

  CsStepStatus _mapStatus(String? status) {
    switch (status) {
      case 'completed':
        return CsStepStatus.completed;
      case 'running':
        return CsStepStatus.running;
      case 'failed':
        return CsStepStatus.failed;
      default:
        return CsStepStatus.pending;
    }
  }

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final ap = ref.watch(autopilotProvider);
    final stages = ap.stages;

    final steps = [
      StepData(
        title: 'Import',
        plainLanguage: stages['import']?['line'] as String?,
        status: _mapStatus(stages['import']?['status'] as String?),
        elapsed: ap.stageElapsedLabel('import'),
      ),
      StepData(
        title: 'Isolate',
        plainLanguage: stages['isolate']?['line'] as String? ?? 'Building sealed container sandbox',
        status: _mapStatus(stages['isolate']?['status'] as String?),
        elapsed: ap.stageElapsedLabel('isolate'),
        error: stages['isolate']?['error'] as String?,
      ),
      StepData(
        title: 'Scan',
        plainLanguage: stages['scan']?['line'] as String? ?? 'Autonomous security testing',
        status: _mapStatus(stages['scan']?['status'] as String?),
        elapsed: ap.stageElapsedLabel('scan'),
        error: stages['scan']?['error'] as String?,
      ),
      StepData(
        title: 'Report',
        plainLanguage: stages['report']?['line'] as String? ?? 'Generating report',
        status: _mapStatus(stages['report']?['status'] as String?),
        elapsed: ap.stageElapsedLabel('report'),
      ),
    ];

    return Dialog(
      backgroundColor: tokens.surface,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(ClairRadius.lg),
        side: BorderSide(color: tokens.border),
      ),
      child: ConstrainedBox(
        constraints: BoxConstraints(
          maxWidth: 580,
          maxHeight: MediaQuery.sizeOf(context).height * 0.85,
        ),
        child: Padding(
          padding: const EdgeInsets.all(ClairSpacing.xl),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  Expanded(
                    child: Row(
                      children: [
                        Icon(Icons.bolt, color: tokens.accent, size: 22),
                        const SizedBox(width: ClairSpacing.xs),
                        Expanded(
                          child: Text(
                            'Autopilot — Full Security Check',
                            overflow: TextOverflow.ellipsis,
                            style: Theme.of(context).textTheme.headlineMedium?.copyWith(
                                  color: tokens.textPrimary,
                                  fontWeight: FontWeight.w700,
                                ),
                          ),
                        ),
                      ],
                    ),
                  ),
                  Text(
                    'Total: ${ap.totalElapsedSeconds}s',
                    style: Theme.of(context).textTheme.labelMedium?.copyWith(
                          color: tokens.textSecondary,
                        ),
                  ),
                  const SizedBox(width: ClairSpacing.xs),
                  IconButton(
                    tooltip: 'Minimise',
                    onPressed: () {
                      ref.read(autopilotProvider.notifier).minimise();
                      Navigator.of(context).pop();
                    },
                    icon: Icon(Icons.minimize, color: tokens.textSecondary, size: 20),
                  ),
                ],
              ),
              const SizedBox(height: ClairSpacing.xs),
              Flexible(
                child: SingleChildScrollView(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Text(
                        'Automated pipeline testing ${widget.project.name} safely inside container isolation.',
                        style: Theme.of(context).textTheme.bodySmall?.copyWith(
                              color: tokens.textSecondary,
                            ),
                      ),
                      const SizedBox(height: ClairSpacing.lg),
                      CsStepper(steps: steps),
                      if (ap.fixHint != null) ...[
                        const SizedBox(height: ClairSpacing.md),
                        Container(
                          padding: const EdgeInsets.all(ClairSpacing.md),
                          decoration: BoxDecoration(
                            color: tokens.warning.withValues(alpha: 0.1),
                            borderRadius: BorderRadius.circular(ClairRadius.md),
                            border: Border.all(color: tokens.warning.withValues(alpha: 0.4)),
                          ),
                          child: Row(
                            children: [
                              Icon(Icons.lightbulb_outline, size: 16, color: tokens.warning),
                              const SizedBox(width: ClairSpacing.xs),
                              Expanded(
                                child: Text(
                                  ap.fixHint!,
                                  style: Theme.of(context).textTheme.bodySmall?.copyWith(
                                        color: tokens.warning,
                                      ),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ],
                      if (ap.cancelError != null) ...[
                        const SizedBox(height: ClairSpacing.sm),
                        Text(
                          ap.cancelError!,
                          style: Theme.of(context).textTheme.bodySmall?.copyWith(
                                color: tokens.critical,
                              ),
                        ),
                      ],
                      if (ap.error != null) ...[
                        const SizedBox(height: ClairSpacing.sm),
                        Text(
                          ap.error!,
                          style: Theme.of(context).textTheme.bodySmall?.copyWith(
                                color: tokens.critical,
                              ),
                        ),
                      ],
                    ],
                  ),
                ),
              ),
              const SizedBox(height: ClairSpacing.lg),
              Divider(height: 1, color: tokens.border),
              const SizedBox(height: ClairSpacing.md),
              Row(
                mainAxisAlignment: MainAxisAlignment.end,
                children: [
                  if (ap.isActive) ...[
                    OutlinedButton.icon(
                      onPressed: () {
                        ref.read(autopilotProvider.notifier).minimise();
                        Navigator.of(context).pop();
                      },
                      icon: const Icon(Icons.minimize, size: 16),
                      label: const Text('Minimise'),
                    ),
                    const SizedBox(width: ClairSpacing.sm),
                  ],
                  if (ap.scanId != null) ...[
                    FilledButton.icon(
                      onPressed: () {
                        Navigator.of(context).pop();
                        context.go('/scans/${ap.scanId}');
                      },
                      icon: const Icon(Icons.open_in_new, size: 16),
                      label: const Text('View Live Scan'),
                    ),
                    const SizedBox(width: ClairSpacing.sm),
                  ],
                  TextButton(
                    onPressed: () async {
                      if (ap.isActive) {
                        final cancelled =
                            await ref.read(autopilotProvider.notifier).cancel();
                        // Keep the dialog open when the server refused the cancel.
                        if (!cancelled) return;
                      }
                      if (context.mounted) Navigator.of(context).pop();
                    },
                    child: Text(ap.isActive ? 'Cancel' : 'Close'),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }
}
