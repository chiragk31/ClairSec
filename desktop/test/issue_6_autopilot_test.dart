import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/features/projects/widgets/autopilot_dialog.dart';
import 'package:desktop/models/project.dart';
import 'package:desktop/providers/autopilot_provider.dart';
import 'package:desktop/providers/projects_provider.dart';
import 'package:desktop/services/projects_service.dart';

class _FakeProjectsService extends ProjectsService {
  int pollCount = 0;
  final String startedAtIso;

  _FakeProjectsService(this.startedAtIso);

  @override
  Future<Map<String, dynamic>> startPipeline({
    String? projectId,
    Map<String, dynamic>? gitImport,
    String? name,
  }) async {
    return {
      'pipeline_id': 'pipe-1',
      'status': 'running',
      'created_at': startedAtIso,
    };
  }

  @override
  Future<Map<String, dynamic>> getPipeline(String pipelineId) async {
    pollCount++;
    return {
      'pipeline_id': pipelineId,
      'status': 'running',
      'created_at': startedAtIso,
      'stages': {
        'import': {'status': 'completed', 'elapsed_s': 1.0, 'line': 'Imported'},
        'isolate': {'status': 'running', 'started_at': startedAtIso, 'line': 'Building'},
        'scan': {'status': 'pending', 'line': 'Waiting'},
        'report': {'status': 'pending', 'line': 'Waiting'},
      },
    };
  }

  @override
  Future<void> cancelPipeline(String pipelineId) async {}
}

void main() {
  testWidgets('Autopilot timer increments and Minimise keeps polling', (tester) async {
    final startedIso = DateTime.now().toUtc().subtract(const Duration(seconds: 5)).toIso8601String();
    final fakeSvc = _FakeProjectsService(startedIso);
    final project = ProjectRecord(
      id: '00000000-0000-0000-0000-000000000001',
      name: 'demo-app',
      sourcePath: '/tmp/demo',
      validationStatus: 'valid',
      validationErrors: const [],
      dependencies: const [],
      isolationReady: true,
      createdAt: DateTime.now().toUtc(),
      updatedAt: DateTime.now().toUtc(),
    );

    final container = ProviderContainer(
      overrides: [projectsServiceProvider.overrideWithValue(fakeSvc)],
    );
    addTearDown(container.dispose);

    await tester.pumpWidget(
      UncontrolledProviderScope(
        container: container,
        child: MaterialApp(
          theme: AppTheme.dark,
          home: Scaffold(
            body: Builder(
              builder: (context) => ElevatedButton(
                onPressed: () => showDialog<void>(
                  context: context,
                  builder: (_) => AutopilotDialog(project: project),
                ),
                child: const Text('Open Autopilot'),
              ),
            ),
          ),
        ),
      ),
    );

    await tester.tap(find.text('Open Autopilot'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 50));

    // Advance 2 seconds: timer ticks & polls
    await tester.pump(const Duration(seconds: 2));
    expect(fakeSvc.pollCount, greaterThanOrEqualTo(2));
    expect(container.read(autopilotProvider).totalElapsedSeconds, greaterThanOrEqualTo(5));

    // Click Minimise
    await tester.tap(find.text('Minimise'));
    await tester.pumpAndSettle();
    expect(find.byType(AutopilotDialog), findsNothing);
    expect(container.read(autopilotProvider).minimised, isTrue);

    final countAtMinimise = fakeSvc.pollCount;
    await tester.pump(const Duration(seconds: 2));
    expect(fakeSvc.pollCount, greaterThan(countAtMinimise));

    // Cancel to clean up periodic timer before test ends
    await container.read(autopilotProvider.notifier).cancel();
  });
}
