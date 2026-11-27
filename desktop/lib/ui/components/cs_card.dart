import 'package:flutter/material.dart';
import '../../core/theme/tokens.dart';

/// Standard card component (UI_SYSTEM.md §7).
/// Flat card with 1px border, title, optional plain-language subtitle, trailing actions.
class CsCard extends StatefulWidget {
  const CsCard({
    super.key,
    this.title,
    this.subtitle,
    this.trailing,
    required this.child,
    this.padding = const EdgeInsets.all(ClairSpacing.lg),
    this.onTap,
    this.borderColor,
    this.backgroundColor,
  });

  final String? title;
  final String? subtitle;
  final Widget? trailing;
  final Widget child;
  final EdgeInsetsGeometry padding;
  final VoidCallback? onTap;
  final Color? borderColor;
  final Color? backgroundColor;

  @override
  State<CsCard> createState() => _CsCardState();
}

class _CsCardState extends State<CsCard> {
  final ValueNotifier<bool> _hovered = ValueNotifier<bool>(false);

  @override
  void dispose() {
    _hovered.dispose();
    super.dispose();
  }

  void _setHovered(bool value) {
    Future.microtask(() {
      if (mounted && _hovered.value != value) {
        _hovered.value = value;
      }
    });
  }

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;

    Widget buildCard(bool hovered) {
      final bg = widget.backgroundColor ?? (hovered && widget.onTap != null ? tokens.surfaceRaised : tokens.surface);
      final borderCol = widget.borderColor ?? (hovered && widget.onTap != null ? tokens.accent : tokens.border);

      return Container(
        decoration: BoxDecoration(
          color: bg,
          borderRadius: BorderRadius.circular(ClairRadius.md),
          border: Border.all(color: borderCol, width: 1),
        ),
        padding: widget.padding,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          mainAxisSize: MainAxisSize.min,
          children: [
            if (widget.title != null || widget.trailing != null) ...[
              Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        if (widget.title != null)
                          Text(
                            widget.title!,
                            style: Theme.of(context).textTheme.headlineSmall?.copyWith(
                                  color: tokens.textPrimary,
                                ),
                          ),
                        if (widget.subtitle != null) ...[
                          const SizedBox(height: ClairSpacing.xs),
                          Text(
                            widget.subtitle!,
                            style: Theme.of(context).textTheme.bodyMedium?.copyWith(
                                  color: tokens.textSecondary,
                                ),
                          ),
                        ],
                      ],
                    ),
                  ),
                  if (widget.trailing != null) widget.trailing!,
                ],
              ),
              const SizedBox(height: ClairSpacing.md),
            ],
            widget.child,
          ],
        ),
      );
    }

    if (widget.onTap != null) {
      return MouseRegion(
        cursor: SystemMouseCursors.click,
        onEnter: (_) => _setHovered(true),
        onExit: (_) => _setHovered(false),
        child: GestureDetector(
          onTap: widget.onTap,
          child: ValueListenableBuilder<bool>(
            valueListenable: _hovered,
            builder: (context, hovered, _) => buildCard(hovered),
          ),
        ),
      );
    }

    return buildCard(false);
  }
}
