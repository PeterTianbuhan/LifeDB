package io.github.petertianbuhan.liferecord;

import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Locale;

/**
 * One image for {@code POST /v1/photos}, as multipart/form-data.
 * The note is optional; the server keeps the first note it stored for those bytes.
 */
final class PhotoMultipart {
    static final int MAX_NOTE = 500;
    static final int MAX_BYTES = 20 * 1024 * 1024;

    /** Headers before the file bytes, and the closing boundary after them. */
    static final class Parts {
        final String contentType;
        final byte[] preamble;
        final byte[] closing;

        Parts(String contentType, byte[] preamble, byte[] closing) {
            this.contentType = contentType;
            this.preamble = preamble;
            this.closing = closing;
        }
    }

    private PhotoMultipart() {
    }

    static Parts parts(String note, String filename) {
        byte[] random = new byte[12];
        new SecureRandom().nextBytes(random);
        String boundary = "liferecord" + hex(random);
        String safeNote = note == null ? "" : note.trim();
        if (safeNote.length() > MAX_NOTE) {
            safeNote = safeNote.substring(0, MAX_NOTE);
        }
        StringBuilder head = new StringBuilder();
        if (!safeNote.isEmpty()) {
            head.append("--").append(boundary).append("\r\n");
            head.append("Content-Disposition: form-data; name=\"note\"\r\n\r\n");
            head.append(safeNote).append("\r\n");
        }
        head.append("--").append(boundary).append("\r\n");
        head.append("Content-Disposition: form-data; name=\"file\"; filename=\"")
                .append(fileName(filename)).append("\"\r\n");
        head.append("Content-Type: application/octet-stream\r\n\r\n");
        byte[] closing = ("\r\n--" + boundary + "--\r\n").getBytes(StandardCharsets.US_ASCII);
        return new Parts(
                "multipart/form-data; boundary=" + boundary,
                head.toString().getBytes(StandardCharsets.UTF_8),
                closing);
    }

    /** Last path segment, with quotes and line breaks removed, at most 120 characters. */
    static String fileName(String raw) {
        String base = raw == null ? "" : raw.replace('\\', '/').trim();
        int slash = base.lastIndexOf('/');
        if (slash >= 0) {
            base = base.substring(slash + 1);
        }
        StringBuilder out = new StringBuilder();
        for (int i = 0; i < base.length() && out.length() < 120; i++) {
            char c = base.charAt(i);
            if (c != '"' && c != '\r' && c != '\n' && c != '\0') {
                out.append(c);
            }
        }
        String name = out.toString().trim();
        return name.isEmpty() ? "photo" : name;
    }

    private static String hex(byte[] bytes) {
        StringBuilder out = new StringBuilder(bytes.length * 2);
        for (byte value : bytes) {
            out.append(String.format(Locale.ROOT, "%02x", value & 0xff));
        }
        return out.toString();
    }
}
