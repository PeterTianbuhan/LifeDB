package io.github.petertianbuhan.liferecord;

/** Persist one choice. Off has no microphone or encoder. */
enum AudioQuality {
    OFF("off", "不录", 0, 0, -1),
    LOW("low", "低音质", 16_000, 16_000, 8),
    HIGH("high", "高音质", 48_000, 96_000, 3);

    final String id, label;
    final int sampleRate, bitRate, frequencyIndex;

    AudioQuality(String id, String label, int sampleRate, int bitRate, int frequencyIndex) {
        this.id = id;
        this.label = label;
        this.sampleRate = sampleRate;
        this.bitRate = bitRate;
        this.frequencyIndex = frequencyIndex;
    }

    static AudioQuality resolve(String saved, boolean legacyMic, String legacyMode) {
        // Do not expand an older speech-only preference into continuous recording.
        if (saved == null) return legacyMic && "all".equals(legacyMode) ? LOW : OFF;
        if (LOW.id.equals(saved)) return LOW;
        if (HIGH.id.equals(saved)) return HIGH;
        return OFF;
    }

    String mode() {
        return this == OFF ? "off" : "all";
    }
}
