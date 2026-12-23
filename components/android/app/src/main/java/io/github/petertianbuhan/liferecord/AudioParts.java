package io.github.petertianbuhan.liferecord;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.File;
import java.io.IOException;
import java.nio.channels.FileChannel;
import java.nio.file.Files;
import java.nio.file.StandardOpenOption;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Only the recorder process writes here. A process death clears its leases, not the files. */
final class AudioParts {
    private static final Pattern PART = Pattern.compile("a-([0-9]{13})\\.aac\\.part");
    private static final Set<File> active = new HashSet<>();

    private AudioParts() {}

    static synchronized File begin(File target) throws IOException {
        File part = new File(target.getPath() + ".part");
        if (target.exists() || !part.createNewFile()) throw new IOException("Recording already exists");
        active.add(part);
        return part;
    }

    static synchronized void release(File part) {
        active.remove(part);
    }

    interface Listener {
        void recovered(File file, long start, long duration, AudioQuality quality);
    }

    static final class Result {
        int recovered, empty, preserved, failed;
        long durationMs, trimmedBytes;
    }

    static Result recover(File directory, Listener listener) {
        Result result = new Result();
        File[] files = directory.listFiles();
        if (files == null) {
            if (directory.exists()) result.failed++;
            return result;
        }
        for (File part : files) {
            Matcher name = PART.matcher(part.getName());
            if (!name.matches() || !Files.isRegularFile(part.toPath(), java.nio.file.LinkOption.NOFOLLOW_LINKS)) continue;
            try {
                recoverOne(part, Long.parseLong(name.group(1)), result, listener);
            } catch (IOException e) {
                // Leave this part for the next pass. Another recording may still be recoverable.
                result.failed++;
            }
        }
        return result;
    }

    private static synchronized void recoverOne(File part, long start, Result result, Listener listener)
            throws IOException {
        if (active.contains(part) || !part.exists()) return;
        long size = Files.size(part.toPath());
        if (size == 0) {
            Files.delete(part.toPath());
            result.empty++;
            return;
        }
        File target = new File(part.getParentFile(), part.getName().substring(0, part.getName().length() - 5));
        Prefix prefix = scan(part, size);
        if (prefix.frames == 0 || prefix.corrupt || target.exists()) {
            // Never overwrite a recording or publish unrecognized bytes as sound.
            Files.move(part.toPath(), new File(part.getPath() + ".unresolved").toPath());
            result.preserved++;
            return;
        }
        if (prefix.bytes < size) {
            // Only trim an incomplete final frame. A crash here leaves a valid .part for next time.
            try (FileChannel file = FileChannel.open(part.toPath(), StandardOpenOption.WRITE)) {
                file.truncate(prefix.bytes);
                file.force(true);
            }
        }
        Files.move(part.toPath(), target.toPath());
        long duration = prefix.frames * Adts.SAMPLES_PER_FRAME * 1000L / prefix.quality.sampleRate;
        result.recovered++;
        result.durationMs += duration;
        result.trimmedBytes += size - prefix.bytes;
        listener.recovered(target, start, duration, prefix.quality);
    }

    private static final class Prefix {
        long bytes, frames;
        AudioQuality quality;
        boolean corrupt;
    }

    private static Prefix scan(File part, long size) throws IOException {
        Prefix prefix = new Prefix();
        byte[] header = new byte[Adts.HEADER_BYTES];
        try (DataInputStream in = new DataInputStream(new BufferedInputStream(Files.newInputStream(part.toPath())))) {
            while (size - prefix.bytes >= header.length) {
                in.readFully(header);
                int length = Adts.frameLength(header, 0);
                AudioQuality quality = ((header[2] >> 2) & 15) == AudioQuality.HIGH.frequencyIndex
                        ? AudioQuality.HIGH : AudioQuality.LOW;
                // Require the exact mono AAC-LC header emitted by this recorder, at a single rate.
                if (length <= header.length || !Arrays.equals(header, Adts.header(length - header.length, quality))
                        || (prefix.quality != null && quality != prefix.quality)) {
                    prefix.corrupt = true;
                    break;
                }
                if (length > size - prefix.bytes) break;
                int payload = length - header.length;
                if (in.skipBytes(payload) != payload) throw new IOException("Short AAC read");
                prefix.bytes += length;
                prefix.frames++;
                prefix.quality = quality;
            }
        }
        return prefix;
    }
}
