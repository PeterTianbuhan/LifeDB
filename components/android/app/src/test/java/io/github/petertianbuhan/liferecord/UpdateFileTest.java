package io.github.petertianbuhan.liferecord;

import org.junit.Test;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

import static org.junit.Assert.*;

public final class UpdateFileTest {
    private static final String SHA = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
    private static final UpdateFile NEXT = new UpdateFile("2.10.0", 21, 3, SHA);

    @Test public void rejectsDowngradeSignerAndIdentityMismatch() {
        assertTrue(NEXT.matches("example", "example", "2.10.0", 21, 20, true));
        assertFalse(NEXT.matches("example", "example", "2.10.0", 21, 20, false));
        assertFalse(NEXT.matches("example", "other", "2.10.0", 21, 20, true));
        assertFalse(NEXT.matches("example", "example", "2.10.0", 21, 21, true));
        assertFalse(NEXT.matches("example", "example", "2.10.0", 21, 22, true));
        assertFalse(NEXT.matches("example", "example", "2.9.9", 21, 20, true));
        assertFalse(NEXT.matches("example", "example", "2.10.0", 22, 20, true));
    }

    @Test public void boundsAndVerifiesExactBytes() throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        NEXT.copy(new ByteArrayInputStream("abc".getBytes(StandardCharsets.UTF_8)), out);
        assertEquals("abc", out.toString("UTF-8"));
        for (String data : new String[]{"ab", "abcde", "abd", ""}) {
            assertThrows(IOException.class, () -> NEXT.copy(new ByteArrayInputStream(
                    data.getBytes(StandardCharsets.UTF_8)), new ByteArrayOutputStream()));
        }
    }

    @Test public void noServerSuppliedPathsOrUnboundedSizes() {
        for (String hash : new String[]{"../", SHA + ".apk", SHA.substring(1), "https://example.org"}) {
            assertThrows(IllegalArgumentException.class, () -> new UpdateFile("2.10.0", 21, 3, hash));
        }
        for (long size : new long[]{0L,-1L,67108865L,Long.MAX_VALUE}) {
            assertThrows(IllegalArgumentException.class, () -> new UpdateFile("2.10.0", 21, size, SHA));
        }
        assertThrows(IllegalArgumentException.class, () -> new UpdateFile("Tap now", 21, 3, SHA));
    }
}
