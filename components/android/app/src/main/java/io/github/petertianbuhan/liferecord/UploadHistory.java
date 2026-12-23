package io.github.petertianbuhan.liferecord;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.ConnectException;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

import javax.net.ssl.SSLException;

/**
 * The last few upload attempts, so the app can show what went up and what failed.
 * One entry per batch; a failed batch keeps its entry and counts attempts until it succeeds.
 */
final class UploadHistory {
    private static final String FILE = "upload_history";
    private static final String KEY = "entries";
    private static final int KEEP = 12;

    static final class Entry {
        String batch;
        long at;
        boolean ok;
        int attempts;
        String error = "";
        long firstHourMs = -1;
        long lastHourMs = -1;
        int audioFiles;
        long audioFromMs = -1;
        long audioToMs = -1;
        long bytes;
        int locations;
        int payments;
        int marks;
    }

    private UploadHistory() {
    }

    /** Reads what a sealed batch contains. Cheap: an hour of events is a few hundred lines. */
    static Entry describe(File batch) {
        Entry entry = new Entry();
        entry.batch = batch.getName();
        File[] files = batch.listFiles();
        if (files == null) {
            return entry;
        }
        for (File file : files) {
            if (Outbox.MANIFEST.equals(file.getName())) {
                continue;
            }
            entry.bytes += file.length();
            if (file.getName().endsWith(".aac")) {
                entry.audioFiles++;
                try {
                    long start = Long.parseLong(file.getName().substring(2, file.getName().length() - 4));
                    entry.audioFromMs = entry.audioFromMs < 0 ? start : Math.min(entry.audioFromMs, start);
                    entry.audioToMs = Math.max(entry.audioToMs, start);
                } catch (NumberFormatException | StringIndexOutOfBoundsException ignored) {
                    // display only
                }
                continue;
            }
            long hour = EventLog.hourOf(file.getName());
            if (hour < 0) {
                continue;
            }
            long hourMs = hour * EventLog.HOUR_MS;
            entry.firstHourMs = entry.firstHourMs < 0 ? hourMs : Math.min(entry.firstHourMs, hourMs);
            entry.lastHourMs = Math.max(entry.lastHourMs, hourMs);
            countEvents(file, entry);
        }
        return entry;
    }

    private static void countEvents(File file, Entry entry) {
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(new FileInputStream(file), StandardCharsets.UTF_8))) {
            String line;
            while ((line = reader.readLine()) != null) {
                if (line.startsWith("{\"type\":\"location\"")) {
                    entry.locations++;
                } else if (line.startsWith("{\"type\":\"payment_notice\"")) {
                    entry.payments++;
                } else if (line.startsWith("{\"type\":\"mark\"")) {
                    entry.marks++;
                }
            }
        } catch (IOException ignored) {
            // The counts are only for display.
        }
    }

    static synchronized void record(Context context, Entry attempt, IOException error) {
        List<Entry> entries = load(context);
        Entry existing = null;
        for (Entry entry : entries) {
            if (entry.batch.equals(attempt.batch)) {
                existing = entry;
                break;
            }
        }
        if (existing == null) {
            existing = attempt;
            entries.add(0, existing);
        }
        existing.at = System.currentTimeMillis();
        existing.attempts++;
        existing.ok = error == null;
        existing.error = error == null ? "" : humanize(error);
        // Newest attempt first.
        entries.remove(existing);
        entries.add(0, existing);
        while (entries.size() > KEEP) {
            entries.remove(entries.size() - 1);
        }
        save(context, entries);
    }

    /** How many attempts in a row have failed, counting from the newest. */
    static int failuresInARow(Context context) {
        int count = 0;
        for (Entry entry : load(context)) {
            if (entry.ok) {
                break;
            }
            count += entry.attempts;
        }
        return count;
    }

    static String humanize(IOException error) {
        if (error instanceof Uploader.HttpError) {
            int code = ((Uploader.HttpError) error).code;
            if (code == 401) {
                return "token 不对，服务器不认";
            }
            if (code == 409) {
                return "服务器校验没通过，稍后会重新核对文件";
            }
            if (code >= 500) {
                return "服务器出错了（HTTP " + code + "）";
            }
            return "服务器拒绝了（HTTP " + code + "）";
        }
        if (error instanceof UnknownHostException) {
            return "没网，或者找不到服务器";
        }
        if (error instanceof SocketTimeoutException) {
            return "连接超时";
        }
        if (error instanceof ConnectException) {
            return "连不上服务器";
        }
        if (error instanceof SSLException) {
            return "加密连接被打断，国内网络常见";
        }
        String message = error.getMessage();
        return message == null || message.isEmpty() ? error.getClass().getSimpleName() : message;
    }

    static synchronized List<Entry> load(Context context) {
        List<Entry> entries = new ArrayList<>();
        try {
            JSONArray array = new JSONArray(prefs(context).getString(KEY, "[]"));
            for (int i = 0; i < array.length(); i++) {
                JSONObject o = array.getJSONObject(i);
                Entry e = new Entry();
                e.batch = o.getString("batch");
                e.at = o.optLong("at");
                e.ok = o.optBoolean("ok");
                e.attempts = o.optInt("attempts");
                e.error = o.optString("error");
                e.firstHourMs = o.optLong("first_hour_ms", -1);
                e.lastHourMs = o.optLong("last_hour_ms", -1);
                e.audioFiles = o.optInt("audio_files");
                e.audioFromMs = o.optLong("audio_from_ms", -1);
                e.audioToMs = o.optLong("audio_to_ms", -1);
                e.bytes = o.optLong("bytes");
                e.locations = o.optInt("locations");
                e.payments = o.optInt("payments");
                e.marks = o.optInt("marks");
                entries.add(e);
            }
        } catch (JSONException ignored) {
            // Start over rather than crash the screen.
        }
        return entries;
    }

    private static void save(Context context, List<Entry> entries) {
        JSONArray array = new JSONArray();
        try {
            for (Entry e : entries) {
                array.put(new JSONObject()
                        .put("batch", e.batch).put("at", e.at).put("ok", e.ok).put("attempts", e.attempts)
                        .put("error", e.error).put("first_hour_ms", e.firstHourMs).put("last_hour_ms", e.lastHourMs)
                        .put("audio_files", e.audioFiles).put("audio_from_ms", e.audioFromMs).put("audio_to_ms", e.audioToMs).put("bytes", e.bytes).put("locations", e.locations)
                        .put("payments", e.payments).put("marks", e.marks));
            }
        } catch (JSONException ignored) {
            return;
        }
        prefs(context).edit().putString(KEY, array.toString()).apply();
    }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(FILE, Context.MODE_PRIVATE);
    }
}
