package io.github.petertianbuhan.liferecord;

import android.content.Context;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.nio.charset.StandardCharsets;

/**
 * Append-only event log, one JSON object per line, one file per hour (events-<epoch hour>.jsonl).
 * Every event has "type" and "t" (epoch milliseconds). Files for past hours are never written again,
 * so the outbox can pick them up.
 */
final class EventLog {
    static final long HOUR_MS = 3_600_000L;
    static final String PREFIX = "events-";
    static final String SUFFIX = ".jsonl";

    private static EventLog shared;

    private final File directory;
    private Writer writer;
    private long writerHour = -1L;

    EventLog(File directory) {
        this.directory = directory;
    }

    /**
     * The one log of this process. The recorder and the notification listener both write to it;
     * two writers on the same hourly file would race with sealing.
     */
    static synchronized EventLog shared(Context context) {
        if (shared == null) {
            shared = new EventLog(new Outbox(Outbox.root(context)).stagingDirectory());
        }
        return shared;
    }

    synchronized void log(String type, long timeMs, Object... keyValues) {
        tryLog(type,timeMs,keyValues);
    }

    synchronized boolean tryLog(String type,long timeMs,Object... keyValues) {
        try {
            JSONObject event = new JSONObject();
            event.put("type", type);
            event.put("t", timeMs);
            for (int i = 0; i + 1 < keyValues.length; i += 2) {
                event.put((String) keyValues[i], keyValues[i + 1]);
            }
            // Events are filed by the time they are written, not by "t". Batched sensor events can
            // describe the previous minute; the server sorts by "t" anyway.
            Writer target = writerFor(System.currentTimeMillis() / HOUR_MS);
            target.write(event.toString());
            target.write('\n');
            target.flush();
            return true;
        } catch (IOException | JSONException ignored) {
            return false;
        }
    }

    /** Closes the current file so that it can be sealed, e.g. when recording stops. */
    synchronized void close() {
        if (writer != null) {
            try {
                writer.close();
            } catch (IOException ignored) {
            }
        }
        writer = null;
        writerHour = -1L;
    }

    /** Closes the file if it belongs to an hour before {@code hour}, so it can be sealed. */
    synchronized void closeIfBefore(long hour) {
        if (writer != null && writerHour < hour) {
            close();
        }
    }

    static long hourOf(String fileName) {
        if (!fileName.startsWith(PREFIX) || !fileName.endsWith(SUFFIX)) {
            return -1L;
        }
        try {
            return Long.parseLong(fileName.substring(PREFIX.length(), fileName.length() - SUFFIX.length()));
        } catch (NumberFormatException error) {
            return -1L;
        }
    }

    private Writer writerFor(long hour) throws IOException {
        if (writer != null && hour == writerHour) {
            return writer;
        }
        close();
        if (!directory.exists() && !directory.mkdirs()) {
            throw new IOException("cannot create " + directory);
        }
        File file = new File(directory, PREFIX + hour + SUFFIX);
        writer = new OutputStreamWriter(new FileOutputStream(file, true), StandardCharsets.UTF_8);
        writerHour = hour;
        return writer;
    }
}
