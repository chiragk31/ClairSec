import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/core/utils/date_formatters.dart';
import 'package:desktop/features/projects/projects_screen.dart';
import 'package:desktop/features/scans/scans_screen.dart';
import 'package:desktop/models/project.dart';
import 'package:desktop/models/scan_summary.dart';
import 'package:desktop/providers/projects_provider.dart';
import 'package:desktop/providers/scans_provider.dart';
import 'package:desktop/services/projects_service.dart';

class _FakeProjectsService extends ProjectsService {
  final List<ProjectRecord> items;
  _FakeProjectsService(this.items);

  @override
  Future<List<ProjectRecord>> listProjects() async => items;
}

void main() {
  test('ClairDateFormat converts UTC to local timezone and formats duration', () {
    final utc = DateTime.utc(2026, 11, 27, 11, 12);
    final local = utc.toLocal();
    final expectedHour = local.hour.toString().padLeft(2, '0');
    final expectedMin = local.minute.toString().padLeft(2, '0');
    expect(
      ClairDateFormat.localDateTime(utc),
      contains(', $expectedHour:$expectedMin'),
    );

    final refNow = utc.add(const Duration(minutes: 3));
    expect(ClairDateFormat.relativeTime(utc, now: refNow), '3 min ago');

    final ended = utc.add(const Duration(minutes: 2, seconds: 5));
    expect(ClairDateFormat.durationBetween(utc, ended), '2m 05s');
    expect(ClairDateFormat.durationBetween(utc, null), isNull);
  });

  testWidgets('ProjectsScreen shows formatted timestamp', (tester) async {
    final created = DateTime.now().toUtc().subtract(const Duration(minutes: 5));

    final project = ProjectRecord(
      id: 'p-1',
      name: 'Timed API',
      sourcePath: '/tmp/timed',
      validationStatus: 'valid',
      validationErrors: const [],
      dependencies: const [],
      isolationReady: true,
      createdAt: created,
      updatedAt: created,
    );

    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          projectsServiceProvider.overrideWithValue(_FakeProjectsService([project])),
        ],
        child: MaterialApp(
          theme: AppTheme.dark,
          home: const ProjectsScreen(),
        ),
      ),
    );
    await tester.pumpAndSettle();

    expect(find.textContaining('5 min ago'), findsOneWidget);
    expect(find.textContaining(ClairDateFormat.localDateTime(created)), findsOneWidget);
  });

  testWidgets('ScansScreen shows formatted timestamp and duration', (tester) async {
    final created = DateTime.now().toUtc().subtract(const Duration(minutes: 5));
    final ended = created.add(const Duration(seconds: 42));
    final scan = ScanSummary(
      id: 's-1',
      projectId: 'p-1',
      projectName: 'Timed API',
      state: ScanState.completed,
      createdAt: created,
      startedAt: created,
      endedAt: ended,
      findingsConfirmed: 1,
    );

    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          scansProvider.overrideWith((ref) async => [scan]),
        ],
        child: MaterialApp(
          theme: AppTheme.dark,
          home: const ScansScreen(),
        ),
      ),
    );
    await tester.pumpAndSettle();

    expect(find.textContaining('Duration 42s'), findsOneWidget);
    expect(find.textContaining(ClairDateFormat.localDateTime(created)), findsOneWidget);
  });
}
