package io.github.petertianbuhan.liferecord;

/** Rules shared by periodic backups and the in-app "back up now" button. */
final class AlbumPolicy {
    private AlbumPolicy() {}
    static boolean canSend(boolean enabled, boolean manual, boolean charging,
                           boolean wifi, boolean cellular) {
        return enabled && (manual || charging) && wifi && !cellular;
    }

    static boolean due(long now, long previous, boolean awaiting) {
        long elapsed = now - previous;
        return previous <= 0 || elapsed < 0 || elapsed >= (awaiting ? 5 : 30) * 60_000L;
    }

    static String summary(int verified, int total) {
        if (total < 0 || verified < 0) return "等待核对";
        return verified == total ? String.format(java.util.Locale.CHINA, "已备份 %,d 项", total)
                : String.format(java.util.Locale.CHINA, "已确认 %,d / %,d", verified, total);
    }
}
