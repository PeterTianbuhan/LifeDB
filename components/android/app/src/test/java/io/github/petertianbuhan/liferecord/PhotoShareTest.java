package io.github.petertianbuhan.liferecord;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.Arrays;
import java.util.List;

public class PhotoShareTest {
    @Test
    public void fileNameDropsPathQuotesAndNewlines() {
        assertEquals("午饭.jpg", PhotoMultipart.fileName("C:\\photos\\午饭.jpg"));
        assertEquals("ab.jpg", PhotoMultipart.fileName("dir/a\"b\n.jpg"));
        assertEquals("photo", PhotoMultipart.fileName("   "));
        assertEquals("photo", PhotoMultipart.fileName(null));
        assertEquals(120, PhotoMultipart.fileName("x".repeat(200)).length());
    }

    @Test
    public void multipartCarriesNoteAndFileBytes() throws Exception {
        byte[] image = new byte[]{(byte) 0xff, (byte) 0xd8, 1, 2, 3};
        PhotoMultipart.Parts parts = PhotoMultipart.parts("午饭\n第二行", "相册/午饭.jpg");
        assertTrue(parts.contentType.startsWith("multipart/form-data; boundary=liferecord"));
        byte[] body = join(parts.preamble, image, parts.closing);
        String boundary = parts.contentType.substring(parts.contentType.indexOf("boundary=") + "boundary=".length());
        String head = new String(parts.preamble, StandardCharsets.UTF_8);
        assertTrue(head.contains("name=\"note\""));
        assertTrue(head.contains("午饭\n第二行"));
        assertTrue(head.contains("filename=\"午饭.jpg\""));
        assertTrue(head.endsWith("\r\n\r\n"));
        assertTrue(new String(parts.closing, StandardCharsets.US_ASCII).contains("--" + boundary + "--"));
        assertEquals(image[0], body[parts.preamble.length]);
        assertEquals(3, body[parts.preamble.length + image.length - 1]);
    }

    @Test
    public void blankNoteIsOmittedAndLongNoteIsCut() {
        PhotoMultipart.Parts blank = PhotoMultipart.parts("  \n ", "a.jpg");
        assertFalse(new String(blank.preamble, StandardCharsets.UTF_8).contains("name=\"note\""));
        String longNote = "备".repeat(PhotoMultipart.MAX_NOTE + 40);
        String head = new String(PhotoMultipart.parts(longNote, "a.jpg").preamble, StandardCharsets.UTF_8);
        int at = head.indexOf("name=\"note\"\r\n\r\n") + "name=\"note\"\r\n\r\n".length();
        String note = head.substring(at, head.indexOf("\r\n--" , at));
        assertEquals(PhotoMultipart.MAX_NOTE, note.length());
    }

    @Test
    public void outboxKeepsBytesUntilDeletedAndDropsAPartialDirectory() throws Exception {
        File root = Files.createTempDirectory("photo-outbox").toFile();
        PhotoOutbox outbox = new PhotoOutbox(root);
        byte[] image = new byte[]{1, 2, 3, 4};
        PhotoOutbox.Item first = outbox.enqueue("dir/a.jpg", "午饭", new ByteArrayInputStream(image));
        Thread.sleep(2);
        PhotoOutbox.Item second = outbox.enqueue("b.png", "", new ByteArrayInputStream(new byte[]{9}));

        List<PhotoOutbox.Item> pending = outbox.pending();
        assertEquals(Arrays.asList(first.name, second.name), Arrays.asList(pending.get(0).name, pending.get(1).name));
        assertEquals("午饭", pending.get(0).note);
        assertEquals("", pending.get(1).note);
        assertEquals("a.jpg", pending.get(0).name);
        assertTrue(Arrays.equals(image, Files.readAllBytes(pending.get(0).image.toPath())));

        File partial = new File(root, "000-partial");
        assertTrue(partial.mkdir());
        assertTrue(new File(partial, "image").createNewFile());
        assertEquals(2, outbox.pending().size());
        assertFalse(partial.exists());

        outbox.delete(pending.get(0));
        assertEquals(1, outbox.pending().size());
        assertEquals("b.png", outbox.pending().get(0).name);

        String longNote = "备".repeat(PhotoMultipart.MAX_NOTE + 20);
        PhotoOutbox.Item trimmed = outbox.enqueue("c.jpg", "  " + longNote + "  ", new ByteArrayInputStream(new byte[]{7}));
        assertEquals(PhotoMultipart.MAX_NOTE, trimmed.note.length());
        assertEquals("备", trimmed.note.substring(0, 1));
    }

    @Test
    public void oversizedPhotoIsNotKept() throws Exception {
        File root = Files.createTempDirectory("photo-outbox-big").toFile();
        PhotoOutbox outbox = new PhotoOutbox(root);
        byte[] tooBig = new byte[PhotoMultipart.MAX_BYTES + 1];
        try {
            outbox.enqueue("big.jpg", "", new ByteArrayInputStream(tooBig));
            fail("expected TooLarge");
        } catch (PhotoOutbox.TooLarge expected) {
            assertEquals(0, outbox.pending().size());
            String[] left = root.list();
            assertTrue(left == null || left.length == 0);
        }
    }

    private static byte[] join(byte[] a, byte[] b, byte[] c) {
        byte[] out = new byte[a.length + b.length + c.length];
        System.arraycopy(a, 0, out, 0, a.length);
        System.arraycopy(b, 0, out, a.length, b.length);
        System.arraycopy(c, 0, out, a.length + b.length, c.length);
        return out;
    }
}
