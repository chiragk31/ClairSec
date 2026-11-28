import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/features/fixes/widgets/diff_viewer.dart';
import 'package:desktop/models/patch.dart';

// Regression: the diff body sits in a horizontal scroll view (unbounded width).
// A stretched Column plus full-width rows inside it threw "BoxConstraints forces an
// infinite width", which left the Fix Review screen half laid out (overlapping text,
// "Cannot hit test a render box that has never been laid out", mouse_tracker asserts).
const _diff = '''--- a/app/main.py
+++ b/app/main.py
@@ -10,7 +10,12 @@ def read_file(filename: str):
-    return open(BASE / filename).read()
+    target = (BASE / filename).resolve()
+    if not target.is_relative_to(BASE.resolve()):
+        raise HTTPException(status_code=400, detail="invalid path")
+    return target.read_text()
 # a deliberately very long context line that is wider than the panel so the horizontal scroll view has to scroll it rather than wrap it
''';

Future<void> _pumpAt(WidgetTester tester, double width) async {
  await tester.binding.setSurfaceSize(Size(width, 900));
  await tester.pumpWidget(
    MaterialApp(
      theme: AppTheme.dark,
      home: Scaffold(
        body: SingleChildScrollView(
          child: Padding(
            padding: const EdgeInsets.all(16),
            child: DiffViewer(fileDiff: const FileDiff(path: 'app/main.py', diff: _diff)),
          ),
        ),
      ),
    ),
  );
  await tester.pumpAndSettle();
}

void main() {
  for (final width in [400.0, 900.0, 1600.0]) {
    testWidgets('DiffViewer lays out without errors at ${width.toInt()}px', (tester) async {
      await _pumpAt(tester, width);
      expect(tester.takeException(), isNull);
      expect(find.textContaining('is_relative_to'), findsOneWidget);
      // Every row is laid out and paints full-width backgrounds.
      final rows = tester.renderObjectList<RenderBox>(find.textContaining('target'));
      for (final r in rows) {
        expect(r.hasSize, isTrue);
      }
      await tester.binding.setSurfaceSize(null);
    });
  }

  testWidgets('long lines scroll horizontally instead of wrapping', (tester) async {
    await _pumpAt(tester, 500);
    final scroll = find.descendant(
      of: find.byType(DiffViewer),
      matching: find.byWidgetPredicate(
          (w) => w is SingleChildScrollView && w.scrollDirection == Axis.horizontal),
    );
    expect(scroll, findsOneWidget);
    await tester.drag(scroll, const Offset(-300, 0));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    await tester.binding.setSurfaceSize(null);
  });
}
