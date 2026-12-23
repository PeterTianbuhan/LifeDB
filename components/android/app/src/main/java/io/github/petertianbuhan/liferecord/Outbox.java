package io.github.petertianbuhan.liferecord;

import android.content.Context;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.TimeZone;
import java.util.UUID;

/**
 * Moves finished files from staging into numbered batches with a manifest (name, bytes, SHA-256).
 * A batch is deleted only after the server confirmed every file.
 *
 * Layout under the app's no-backup directory:
 *   staging/events-<hour>.jsonl   staging/audio/a-<start ms>.aac(.part)
 *   outbox/<batch id>/manifest.json + files
 */
final class Outbox {
    static final String MANIFEST = "manifest.json";
    private static final long MAX_BACKLOG_BYTES = 2L * 1024 * 1024 * 1024;

    private final File staging;
    private final File audio;
    private final File outbox;

    Outbox(File root) {
        staging = new File(root, "staging");
        audio = new File(staging, "audio");
        outbox = new File(root, "outbox");
    }

    static File root(Context context) {
        return new File(context.getNoBackupFilesDir(), "liferecord");
    }

    File stagingDirectory() {
        return staging;
    }

    File audioDirectory() {
        return audio;
    }

    /**
     * Seals event files of hours before {@code beforeHour} into one batch and all finished audio
     * files into another. Audio is kept apart so it can wait for Wi-Fi while events still go up
     * every hour. Returns the new batches (zero, one or two).
     */
    synchronized List<File> seal(long beforeHour, String deviceName, String appVersion) throws IOException {
        List<File> events = new ArrayList<>();
        File[] staged = staging.listFiles();
        if (staged != null) {
            for (File file : staged) {
                long hour = EventLog.hourOf(file.getName());
                if (file.isFile() && hour >= 0 && hour < beforeHour) {
                    events.add(file);
                }
            }
        }
        List<File> audioFiles = new ArrayList<>();
        File[] recorded = audio.listFiles();
        if (recorded != null) {
            for (File file : recorded) {
                if (file.isFile() && file.getName().endsWith(".aac")) {
                    audioFiles.add(file);
                }
            }
        }
        List<File> sealed = new ArrayList<>();
        if (!events.isEmpty()) {
            sealed.add(sealFiles(events, "events", deviceName, appVersion));
        }
        if (!audioFiles.isEmpty()) {
            sealed.add(sealFiles(audioFiles, "audio", deviceName, appVersion));
        }
        return sealed;
    }

    /** True for a batch that holds only recordings. */
    static boolean isAudioBatch(File batch) {
        String[] names = batch.list();
        if (names == null) {
            return false;
        }
        boolean any = false;
        for (String name : names) {
            if (name.endsWith(".aac")) {
                any = true;
            } else if (!MANIFEST.equals(name)) {
                return false;
            }
        }
        return any;
    }

    private File sealFiles(List<File> files, String kind, String deviceName, String appVersion) throws IOException {
        String id = batchId();
        File batch = new File(outbox, id);
        if (!batch.mkdirs()) {
            throw new IOException("cannot create " + batch);
        }
        JSONArray entries = new JSONArray();
        try {
            for (File file : files) {
                File target = new File(batch, file.getName());
                if (!file.renameTo(target)) {
                    throw new IOException("cannot move " + file);
                }
                entries.put(new JSONObject()
                        .put("name", target.getName())
                        .put("bytes", target.length())
                        .put("sha256", sha256(target)));
            }
            JSONObject manifest = new JSONObject()
                    .put("batch", id)
                    .put("kind", kind)
                    .put("device", deviceName)
                    .put("app_version", appVersion)
                    .put("created_at", System.currentTimeMillis())
                    .put("files", entries);
            writeAtomically(new File(batch, MANIFEST), manifest.toString(2));
        } catch (JSONException error) {
            throw new IOException(error);
        }
        return batch;
    }

    /** Batches waiting for upload, oldest first. Batches without a manifest (interrupted seal) are repaired. */
    synchronized List<File> pending() {
        File[] batches = outbox.listFiles(File::isDirectory);
        if (batches == null) {
            return new ArrayList<>();
        }
        Arrays.sort(batches, (a, b) -> a.getName().compareTo(b.getName()));
        List<File> ready = new ArrayList<>();
        for (File batch : batches) {
            if (new File(batch, MANIFEST).isFile()) {
                ready.add(batch);
            } else {
                returnToStaging(batch);
            }
        }
        return ready;
    }

    synchronized void delete(File batch) {
        deleteRecursively(batch);
    }

    synchronized long backlogBytes() {
        return sizeOf(outbox);
    }

    /** Drops the oldest batches while the backlog is over the limit. Returns how many were dropped. */
    synchronized int enforceLimit() {
        int dropped = 0;
        List<File> batches = pending();
        while (sizeOf(outbox) > MAX_BACKLOG_BYTES && !batches.isEmpty()) {
            deleteRecursively(batches.remove(0));
            dropped++;
        }
        return dropped;
    }

    static String sha256(File file) throws IOException {
        try (InputStream input = new FileInputStream(file)) {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] buffer = new byte[64 * 1024];
            int read;
            while ((read = input.read(buffer)) > 0) {
                digest.update(buffer, 0, read);
            }
            StringBuilder hex = new StringBuilder();
            for (byte value : digest.digest()) {
                hex.append(String.format(Locale.ROOT, "%02x", value));
            }
            return hex.toString();
        } catch (NoSuchAlgorithmException error) {
            throw new IOException(error);
        }
    }

    private void returnToStaging(File batch) {
        File[] files = batch.listFiles();
        if (files != null) {
            for (File file : files) {
                File home = file.getName().endsWith(".aac") ? audio : staging;
                //noinspection ResultOfMethodCallIgnored
                home.mkdirs();
                //noinspection ResultOfMethodCallIgnored
                file.renameTo(new File(home, file.getName()));
            }
        }
        deleteRecursively(batch);
    }

    private static String batchId() {
        SimpleDateFormat format = new SimpleDateFormat("yyyyMMdd'T'HHmmss'Z'", Locale.ROOT);
        format.setTimeZone(TimeZone.getTimeZone("UTC"));
        return format.format(new Date()) + "-" + UUID.randomUUID().toString().substring(0, 6);
    }

    private static void writeAtomically(File file, String content) throws IOException {
        File temp = new File(file.getPath() + ".tmp");
        try (OutputStream output = new FileOutputStream(temp)) {
            output.write(content.getBytes(StandardCharsets.UTF_8));
            output.flush();
        }
        if (!temp.renameTo(file)) {
            throw new IOException("cannot write " + file);
        }
    }

    private static long sizeOf(File file) {
        if (file.isFile()) {
            return file.length();
        }
        long total = 0L;
        File[] children = file.listFiles();
        if (children != null) {
            for (File child : children) {
                total += sizeOf(child);
            }
        }
        return total;
    }

    private static void deleteRecursively(File file) {
        File[] children = file.listFiles();
        if (children != null) {
            for (File child : children) {
                deleteRecursively(child);
            }
        }
        //noinspection ResultOfMethodCallIgnored
        file.delete();
    }
}
