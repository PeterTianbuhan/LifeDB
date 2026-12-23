package io.github.petertianbuhan.liferecord;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

/** The server supplies no URL, filename or command. Only a digest can name an APK. */
final class UpdateFile {
    final String name, sha;
    final int code;
    final long size;

    UpdateFile(String name, int code, long size, String sha) {
        if (!name.matches("[0-9]{1,6}\\.[0-9]{1,6}\\.[0-9]{1,6}") || code <= 0 ||
                size <= 0 || size > 64L * 1024 * 1024 || !sha.matches("[a-f0-9]{64}")) {
            throw new IllegalArgumentException("Bad release metadata");
        }
        this.name = name;
        this.code = code;
        this.size = size;
        this.sha = sha;
    }

    boolean matches(String packageName, String expected, String versionName, long versionCode,
                    long installed, boolean sameSigner) {
        return sameSigner && expected.equals(packageName) && code > installed
                && name.equals(versionName) && code == versionCode;
    }

    void copy(InputStream in, OutputStream out) throws IOException {
        MessageDigest digest;
        try {
            digest = MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
        byte[] buffer = new byte[65536];
        long total = 0;
        for (int n; (n = in.read(buffer)) >= 0;) {
            total += n;
            if (total > size) throw new IOException("APK too large");
            digest.update(buffer, 0, n);
            out.write(buffer, 0, n);
        }
        StringBuilder actual = new StringBuilder();
        for (byte b : digest.digest()) {
            actual.append(Character.forDigit((b & 255) >>> 4, 16));
            actual.append(Character.forDigit(b & 15, 16));
        }
        if (total != size || !sha.contentEquals(actual)) throw new IOException("APK integrity mismatch");
    }
}
