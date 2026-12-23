package io.github.petertianbuhan.liferecord;

import static org.junit.Assert.*;
import org.junit.Test;

public class AudioQualityTest {
    @Test public void upgradeKeepsContinuousQualityAndNeverEnablesNewRecording() {
        assertEquals(AudioQuality.LOW, AudioQuality.resolve(null, true, "all"));
        assertEquals(AudioQuality.OFF, AudioQuality.resolve(null, false, "all"));
        assertEquals(AudioQuality.OFF, AudioQuality.resolve(null, true, "gate"));
        assertEquals(AudioQuality.OFF, AudioQuality.resolve(null, true, null));
        assertEquals(AudioQuality.OFF, AudioQuality.resolve("invalid", true, "all"));
    }

    @Test public void selectorRestoresChoices() {
        for (AudioQuality q : AudioQuality.values()) {
            assertEquals(q, AudioQuality.resolve(q.id, false, "gate"));
        }
        assertEquals("all", AudioQuality.LOW.mode());
        assertEquals("all", AudioQuality.HIGH.mode());
        assertEquals("off", AudioQuality.OFF.mode());
    }

    @Test public void bothQualitiesHaveCorrectAdtsHeaders() {
        assertEquals(16_000, AudioQuality.LOW.bitRate);
        assertEquals(96_000, AudioQuality.HIGH.bitRate);
        int[] adtsRates = {96_000, 88_200, 64_000, 48_000, 44_100, 32_000, 24_000, 22_050, 16_000};
        for (AudioQuality q : new AudioQuality[]{AudioQuality.LOW, AudioQuality.HIGH}) {
            for (int size : new int[]{85, 200, 400, 1024, 8184}) {
                byte[] header = Adts.header(size, q);
                assertEquals(7, header.length);
                assertEquals(size+7, Adts.frameLength(header, 0));
                assertEquals(0xFF, header[0] & 0xFF);
                assertEquals(0xF1, header[1] & 0xFF);
                assertEquals(1, (header[2] & 0xC0) >> 6);
                assertEquals(q.sampleRate, adtsRates[(header[2] & 0x3C) >> 2]);
                assertEquals(1, ((header[2] & 0x01) << 2) | ((header[3] & 0xC0) >> 6));
            }
        }
        assertThrows(IllegalArgumentException.class, () -> Adts.header(200, AudioQuality.OFF));
        assertThrows(IllegalArgumentException.class, () -> Adts.header(8185, AudioQuality.HIGH));
    }
}
