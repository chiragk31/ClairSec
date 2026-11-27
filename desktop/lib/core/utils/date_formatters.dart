/// Shared local-timezone date, relative time, and duration formatters (Issue 8).
class ClairDateFormat {
  const ClairDateFormat._();

  static const _months = [
    'Jan',
    'Feb',
    'Mar',
    'Apr',
    'May',
    'Jun',
    'Jul',
    'Aug',
    'Sep',
    'Oct',
    'Nov',
    'Dec',
  ];

  /// Formats [dt] in the local timezone as e.g. `27 Nov 2026, 16:42`.
  static String localDateTime(DateTime dt) {
    final local = dt.toLocal();
    final day = local.day;
    final month = _months[local.month - 1];
    final year = local.year;
    final hour = local.hour.toString().padLeft(2, '0');
    final minute = local.minute.toString().padLeft(2, '0');
    return '$day $month $year, $hour:$minute';
  }

  /// Formats [dt] relative to [now] (defaults to `DateTime.now()`).
  static String relativeTime(DateTime dt, {DateTime? now}) {
    final ref = (now ?? DateTime.now()).toLocal();
    final local = dt.toLocal();
    final diff = ref.difference(local);
    if (diff.isNegative || diff.inSeconds < 60) {
      return 'just now';
    }
    if (diff.inMinutes < 60) {
      return '${diff.inMinutes} min ago';
    }
    if (diff.inHours < 24) {
      return '${diff.inHours} hr ago';
    }
    return '${diff.inDays} d ago';
  }

  /// Combined local timestamp + relative label: `27 Nov 2026, 16:42 (3 min ago)`.
  static String timestampWithRelative(DateTime dt, {DateTime? now}) {
    return '${localDateTime(dt)} (${relativeTime(dt, now: now)})';
  }

  /// Formats the elapsed duration between [start] and [end], or `null` if incomplete.
  static String? durationBetween(DateTime? start, DateTime? end) {
    if (start == null || end == null) return null;
    final diff = end.difference(start);
    final totalSeconds = diff.inSeconds < 0 ? 0 : diff.inSeconds;
    if (totalSeconds < 60) {
      return '${totalSeconds}s';
    }
    final minutes = totalSeconds ~/ 60;
    final seconds = totalSeconds % 60;
    if (minutes < 60) {
      return '${minutes}m ${seconds.toString().padLeft(2, '0')}s';
    }
    final hours = minutes ~/ 60;
    final remMinutes = minutes % 60;
    return '${hours}h ${remMinutes.toString().padLeft(2, '0')}m';
  }
}
