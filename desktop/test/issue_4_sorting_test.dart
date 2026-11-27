import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/features/projects/projects_screen.dart';
import 'package:desktop/models/project.dart';
import 'package:desktop/providers/projects_provider.dart';
import 'package:desktop/services/projects_service.dart';

class _FakeProjectsService extends ProjectsService {
  final List<ProjectRecord> items;
  _FakeProjectsService(this.items);

  @override
  Future<List<ProjectRecord>> listProjects() async => items;
}

void main() {
  testWidgets('ProjectsScreen renders newest project at the top with id tie-break', (tester) async {
    tester.view.physicalSize = const Size(1400, 1800);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });
    final t0 = DateTime.utc(2026, 11, 27, 10, 0);
    final t1 = DateTime.utc(2026, 11, 27, 10, 5);

    final unsorted = [
      ProjectRecord(
        id: 'id-1',
        name: 'Oldest Project',
        sourcePath: '/tmp/old',
        validationStatus: 'valid',
        validationErrors: const [],
        dependencies: const [],
        isolationReady: true,
        createdAt: t0,
        updatedAt: t0,
      ),
      ProjectRecord(
        id: 'id-2',
        name: 'Tie Older ID',
        sourcePath: '/tmp/b',
        validationStatus: 'valid',
        validationErrors: const [],
        dependencies: const [],
        isolationReady: true,
        createdAt: t1,
        updatedAt: t1,
      ),
      ProjectRecord(
        id: 'id-3',
        name: 'Newest Tie Top',
        sourcePath: '/tmp/c',
        validationStatus: 'valid',
        validationErrors: const [],
        dependencies: const [],
        isolationReady: true,
        createdAt: t1,
        updatedAt: t1,
      ),
    ];

    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          projectsServiceProvider.overrideWithValue(_FakeProjectsService(unsorted)),
        ],
        child: MaterialApp(
          theme: AppTheme.dark,
          home: const ProjectsScreen(),
        ),
      ),
    );
    await tester.pumpAndSettle();

    final topPos = tester.getTopLeft(find.text('Newest Tie Top')).dy;
    final midPos = tester.getTopLeft(find.text('Tie Older ID')).dy;
    final botPos = tester.getTopLeft(find.text('Oldest Project')).dy;

    expect(topPos, lessThan(midPos));
    expect(midPos, lessThan(botPos));
  });
}
