package io.github.petertianbuhan.liferecord;

import static org.junit.Assert.*;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.Arrays;

import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

public class AudioPartsTest {
    @Rule public TemporaryFolder dir = new TemporaryFolder();
    private static final long START = 1700000000000L;
    private static final AudioParts.Listener NO_RECOVERY = (f,t,d,q) -> fail("Unexpected recovery");

    private File file(int index) {
        return new File(dir.getRoot(), "a-" + (START + index) + ".aac");
    }

    private File part(int index, byte[] data) throws IOException {
        File path = new File(file(index).getPath() + ".part");
        Files.write(path.toPath(), data);
        return path;
    }

    private static byte[] frames(AudioQuality q, int... sizes) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (int size : sizes) {
            out.write(Adts.header(size, q));
            out.write(new byte[size]);
        }
        return out.toByteArray();
    }

    @Test public void allTailCutsKeepTheExactPrefixAtBothRatesAndRunOnlyOnce() throws IOException {
        for (AudioQuality q : new AudioQuality[]{AudioQuality.LOW, AudioQuality.HIGH}) {
            byte[] first = frames(q, 80, 71, 100);
            byte[] full = frames(q, 80, 71, 100, 16);
            for (int cut = first.length; cut <= full.length; cut++) {
                int id = q.sampleRate + cut;
                File path = part(id, Arrays.copyOf(full, cut));
                byte[] expected = cut == full.length ? full : first;
                long duration = (cut == full.length ? 4L : 3L) * 1024 * 1000 / q.sampleRate;
                int[] calls = {0};
                AudioParts.Result result = AudioParts.recover(dir.getRoot(), (out, start, ms, rate) -> {
                    assertEquals(file(id), out);
                    assertEquals(START + id, start);
                    assertEquals(duration, ms);
                    assertEquals(q, rate);
                    calls[0]++;
                });
                assertEquals(1, calls[0]);
                assertEquals(duration, result.durationMs);
                assertEquals(cut - expected.length, result.trimmedBytes);
                assertEquals(1, result.recovered);
                assertEquals(0, result.failed);
                assertFalse(path.exists());
                assertArrayEquals(expected, Files.readAllBytes(file(id).toPath()));
                AudioParts.recover(dir.getRoot(), NO_RECOVERY);
            }
        }
    }

    @Test public void ignoreLiveWriterAndProtectExistingFiles() throws IOException {
        File target = file(1);
        File open = AudioParts.begin(target);
        byte[] data = frames(AudioQuality.LOW, 87);
        try {
            Files.write(open.toPath(), data);
            assertThrows(IOException.class, () -> AudioParts.begin(target));
            AudioParts.recover(dir.getRoot(), NO_RECOVERY);
            assertArrayEquals(data, Files.readAllBytes(open.toPath()));
        } finally {
            AudioParts.release(open);
        }
        assertEquals(1, AudioParts.recover(dir.getRoot(), (f,t,d,q) -> {}).recovered);
        assertThrows(IOException.class, () -> AudioParts.begin(target));
        byte[] other = frames(AudioQuality.HIGH, 156);
        File conflict = part(1, other);
        assertEquals(1, AudioParts.recover(dir.getRoot(), NO_RECOVERY).preserved);
        assertArrayEquals(data, Files.readAllBytes(target.toPath()));
        assertArrayEquals(other, Files.readAllBytes(new File(conflict + ".unresolved").toPath()));
    }

    @Test public void keepSuspiciousDataOutOfUploadAndContinueWithOtherFiles() throws IOException {
        File empty = part(0, new byte[0]);
        File wrong = part(1, new byte[]{1,2,3,4,5,6,7,8});
        File shortPart = part(2, Arrays.copyOf(frames(AudioQuality.HIGH, 80), 24));
        byte[] mixed = frames(AudioQuality.LOW, 11, 12);
        System.arraycopy(Adts.header(12, AudioQuality.HIGH), 0, mixed, 18, Adts.HEADER_BYTES);
        File corrupt = part(3, mixed);
        File unknown = dir.newFile("upload.aac.part");
        part(4, frames(AudioQuality.HIGH, 105, 125));
        AudioParts.Result result = AudioParts.recover(dir.getRoot(), (f,t,d,q) -> assertEquals(file(4), f));
        assertEquals(1, result.empty);
        assertEquals(3, result.preserved);
        assertEquals(1, result.recovered);
        assertFalse(empty.exists());
        assertTrue(unknown.exists());
        for (File f : new File[]{wrong, shortPart, corrupt}) assertTrue(new File(f + ".unresolved").exists());
        for (int i = 0; i < 4; i++) assertFalse(file(i).exists());
        AudioParts.recover(dir.getRoot(), NO_RECOVERY);
    }

    @Test public void aFailedMoveLeavesSourceForRetry() throws IOException {
        File bad = part(1, new byte[]{42});
        Files.write(new File(bad + ".unresolved").toPath(), new byte[]{7});
        part(2, frames(AudioQuality.LOW, 180));
        AudioParts.Result result = AudioParts.recover(dir.getRoot(), (f,t,d,q) -> assertEquals(file(2), f));
        assertEquals(1, result.failed);
        assertEquals(1, result.recovered);
        assertArrayEquals(new byte[]{42}, Files.readAllBytes(bad.toPath()));
    }
}
