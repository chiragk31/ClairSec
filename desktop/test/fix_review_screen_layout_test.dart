import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/features/fixes/fix_review_screen.dart';
import 'package:desktop/models/finding.dart';
import 'package:desktop/models/patch.dart';
import 'package:desktop/providers/findings_provider.dart';
import 'package:desktop/providers/patches_provider.dart';

// Reproduces the reported Fix Review screen: a confirmed PATH_TRAVERSAL finding whose
// patch was applied but left the exploit working (unresolved). Before the DiffViewer
// fix this threw "BoxConstraints forces an infinite width" and the screen painted
// half-laid-out, overlapping text.
final _finding = Finding.fromJson({
  'id': 'f1',
  'scan_id': 's1',
  'title': 'PATH_TRAVERSAL at /files/{filename}',
  'category': 'PATH_TRAVERSAL',
  'cwe': 'CWE-22',
  'severity': 'high',
  'confidence': 'high',
  'route_template': '/files/{filename}',
  'method': 'GET',
  'description': 'Confirmed PATH_TRAVERSAL vulnerability on route /files/{filename} [GET].',
  'impact': 'CVSS v3.1 7.5 (HIGH)',
  'runtime_confirmed': true,
  'status': 'confirmed',
  'oracle_rule_id': 'ORACLE-PATH-TRAVERSAL-001',
  'reproduction_summary': 'Reproduced: /files/..%2fapp/main.py leaked source.',
  'created_at': '2026-11-28T10:00:00Z',
});

final _patch = Patch.fromJson({
  'id': 'p1',
  'finding_id': 'f1',
  'scan_id': 's1',
  'finding_title': 'PATH_TRAVERSAL at /files/{filename}',
  'root_cause': 'User-controlled filename joined to a base directory without containment.',
  'rationale': 'Resolve the joined path and reject anything outside the base directory.',
  'applied': true,
  'files': [
    {
      'path': 'app/main.py',
      'diff': '--- a/app/main.py\n+++ b/app/main.py\n@@ -10,2 +10,5 @@\n'
          '-    return open(BASE / filename).read()\n'
          '+    target = (BASE / filename).resolve()\n'
          '+    if not target.is_relative_to(BASE.resolve()):\n'
          '+        raise HTTPException(status_code=400, detail="invalid path")\n'
          '+    return target.read_text()  # a long trailing comment so this line is wider than the panel\n',
    }
  ],
  'diffStats': {'added': 4, 'removed': 1, 'files': 1},
  'validation': {'astParsed': true, 'pathCheckPassed': true, 'sizeOk': true},
  'verification': {
    'outcome': 'unresolved',
    'outcomeReason': 'exploit_still_succeeded',
    'rebuildOk': true,
    'originalExploit': {'ran': true, 'exploited': true},
    'functionalSuite': {'ran': false, 'source': 'none'},
    'variantAttack': {'ran': false},
    'endpointPreserved': {'ran': false},
    'durationSeconds': 12.5,
  },
});

void main() {
  for (final width in [900.0, 1300.0, 1700.0]) {
    testWidgets('Fix Review renders a patch without layout errors at ${width.toInt()}px',
        (tester) async {
      await tester.binding.setSurfaceSize(Size(width, 1000));
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            findingByIdProvider('f1').overrideWithValue(_finding),
            patchForFindingProvider('f1').overrideWithValue(_patch),
          ],
          child: MaterialApp(
            theme: AppTheme.dark,
            home: const FixReviewScreen(findingId: 'f1'),
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      expect(find.textContaining('is_relative_to'), findsOneWidget);
      await tester.binding.setSurfaceSize(null);
    });
  }
}
