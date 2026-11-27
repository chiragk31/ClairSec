import 'dart:async';
import 'dart:ui';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/ui/components/cs_card.dart';

void main() {
  testWidgets('Mouse hover over CsCard during periodic tree rebuilds raises no FlutterError', (tester) async {
    final errors = <FlutterErrorDetails>[];
    final prevOnError = FlutterError.onError;
    FlutterError.onError = (details) {
      errors.add(details);
    };

    Timer? timer;
    try {
      await tester.pumpWidget(
        MaterialApp(
          theme: AppTheme.dark,
          home: Scaffold(
            body: StatefulBuilder(
              builder: (context, setState) {
                timer ??= Timer.periodic(const Duration(milliseconds: 50), (_) {
                  if (context.mounted) setState(() {});
                });
                return Column(
                  children: [
                    CsCard(
                      key: const ValueKey('card-1'),
                      title: 'Card 1',
                      onTap: () {},
                      child: const Text('Body 1'),
                    ),
                    CsCard(
                      key: const ValueKey('card-2'),
                      title: 'Card 2',
                      onTap: () {},
                      child: const Text('Body 2'),
                    ),
                  ],
                );
              },
            ),
          ),
        ),
      );

      final gesture = await tester.createGesture(kind: PointerDeviceKind.mouse);
      await gesture.addPointer(location: Offset.zero);
      addTearDown(gesture.removePointer);

      await gesture.moveTo(tester.getCenter(find.text('Card 1')));
      await tester.pump(const Duration(milliseconds: 60));
      await gesture.moveTo(tester.getCenter(find.text('Card 2')));
      await tester.pump(const Duration(milliseconds: 60));
      await gesture.moveTo(const Offset(500, 500));
      await tester.pump(const Duration(milliseconds: 60));

      expect(tester.takeException(), isNull);
      expect(errors, isEmpty);
    } finally {
      timer?.cancel();
      FlutterError.onError = prevOnError;
    }
  });
}
