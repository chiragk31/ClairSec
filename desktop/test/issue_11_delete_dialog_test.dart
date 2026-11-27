import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/features/projects/projects_screen.dart';

void main() {
  testWidgets('DeleteProjectDialog lists removed items and requires explicit confirm', (tester) async {
    bool? result;
    await tester.pumpWidget(
      MaterialApp(
        theme: AppTheme.dark,
        home: Scaffold(
          body: Builder(
            builder: (context) => ElevatedButton(
              onPressed: () async {
                result = await showDialog<bool>(
                  context: context,
                  builder: (_) => const DeleteProjectDialog(projectName: 'my-api'),
                );
              },
              child: const Text('Open'),
            ),
          ),
        ),
      ),
    );

    await tester.tap(find.text('Open'));
    await tester.pumpAndSettle();

    expect(find.text('Delete my-api?'), findsOneWidget);
    expect(find.textContaining('Docker containers'), findsOneWidget);
    expect(find.textContaining('original source folder on disk will NOT be touched'), findsOneWidget);

    await tester.tap(find.text('Delete project'));
    await tester.pumpAndSettle();
    expect(result, isTrue);
  });
}
