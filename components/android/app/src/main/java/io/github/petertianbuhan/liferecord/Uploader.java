package io.github.petertianbuhan.liferecord;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.HashSet;
import java.util.Set;

/**
 * HTTPS client for the LifeRecord server. Blocking; call it from the I/O thread.
 *
 *   PUT  /v1/batches/{batch}/files/{name}   raw bytes, X-Sha256 header
 *   POST /v1/batches/{batch}/commit         manifest.json; 200 only after the server verified every file
 *   POST /v1/heartbeat                      small JSON status
 *   POST /v1/photos                         one image, multipart, optional note
 */
final class Uploader {
    private static final int CONNECT_TIMEOUT_MS = 20_000;
    private static final int READ_TIMEOUT_MS = 120_000;
    /**
     * Each request is tried this many times before the whole batch waits for the next round.
     * From mainland China a TLS handshake to the server fails about one time in four; a batch
     * is a dozen requests, so without this almost no batch would get through in one go.
     */
    private static final int ATTEMPTS = 4;

    /** The server answered, and the answer was not 2xx. Retrying the same request won't help unless it's 5xx. */
    static final class HttpError extends IOException {
        final int code;

        HttpError(int code, String message) {
            super(message);
            this.code = code;
        }
    }

    private interface Request {
        void run() throws IOException;
    }

    private final String baseUrl;
    private final String token;

    Uploader(String baseUrl, String token) {
        this.baseUrl = baseUrl;
        this.token = token;
    }

    /** Uploads one sealed batch. Returns normally only when the server accepted it. */
    void upload(File batch, boolean retry) throws IOException {
        String id = batch.getName();
        byte[] manifest = Files.readAllBytes(new File(batch, Outbox.MANIFEST).toPath());
        try {
            JSONArray files = new JSONObject(new String(manifest, StandardCharsets.UTF_8)).getJSONArray("files");
            // Only a retry needs a probe. Commit either finishes the batch or names the gaps.
            Set<String> missing = new HashSet<>();
            if (retry) {
                withRetries(() -> commit(id, manifest, files.length(), missing));
                if (missing.isEmpty()) return;
            }
            for (int i = 0; i < files.length(); i++) {
                JSONObject entry = files.getJSONObject(i);
                String name = entry.getString("name");
                // Only local manifest entries can name files, never the server response.
                if (retry && !missing.contains(name)) continue;
                File file = new File(batch, name);
                String sha256 = entry.getString("sha256");
                withRetries(() -> putFile(id, file, sha256));
            }
            withRetries(() -> commit(id, manifest, files.length(), null));
        } catch (JSONException error) {
            throw new IOException("bad manifest in " + id, error);
        }
    }

    private void commit(String id, byte[] manifest, int count, Set<String> missing) throws IOException {
        HttpURLConnection connection = open("/v1/batches/" + encode(id) + "/commit", "POST");
        try {
            connection.setRequestProperty("Content-Type", "application/json");
            send(connection, manifest);
            if (missing != null && connection.getResponseCode() == 409) {
                JSONObject reply = new JSONObject(readBody(connection.getErrorStream(), 1024 * 1024));
                JSONArray names = reply.getJSONArray("files");
                if (names.length() == 0 || names.length() > count) throw new HttpError(409, "Invalid missing files");
                for (int i = 0; i < names.length(); i++) missing.add(names.getString(i));
                return;
            }
            checkResponse(connection);
            JSONObject reply = new JSONObject(readBody(connection.getInputStream(), 16384));
            if (!Boolean.TRUE.equals(reply.opt("ok")) ||
                    !("committed".equals(reply.opt("already")) || Integer.valueOf(count).equals(reply.opt("files")))) {
                throw new IOException("Unconfirmed batch");
            }
        } catch (JSONException error) {
            if (connection.getResponseCode() == 409) throw new HttpError(409, "Batch conflict");
            throw new IOException("Invalid commit response", error);
        } finally {
            connection.disconnect();
        }
    }

    /** One photo. Returns normally only when the server stored it (a duplicate counts). */
    void uploadPhoto(File image, String name, String note) throws IOException {
        PhotoMultipart.Parts parts = PhotoMultipart.parts(note, name);
        withRetries(() -> postPhoto(parts, image));
    }

    String heartbeat(JSONObject status) throws IOException {
        String[] reply = new String[1];
        byte[] body = status.toString().getBytes(StandardCharsets.UTF_8);
        withRetries(() -> {
            HttpURLConnection connection = open("/v1/heartbeat", "POST");
            connection.setRequestProperty("Content-Type", "application/json");
            send(connection, body);
            reply[0] = smallResponse(connection);
        });
        return reply[0];
    }

    String latestVersion() throws IOException {
        String[] reply = new String[1];
        withRetries(() -> reply[0] = smallResponse(open("/v1/updates/android", "GET")));
        return reply[0];
    }

    void download(UpdateFile update, File file) throws IOException {
        withRetries(() -> {
            HttpURLConnection connection = open("/v1/updates/android/" + update.sha + ".apk", "GET");
            try {
                checkResponse(connection);
                try (InputStream in = connection.getInputStream(); FileOutputStream out = new FileOutputStream(file)) {
                    update.copy(in, out);
                }
            } finally {
                connection.disconnect();
            }
        });
    }

    private static void checkResponse(HttpURLConnection connection) throws IOException {
        int code = connection.getResponseCode();
        if (code != 200) throw new HttpError(code, "HTTP " + code);
    }

    private static String smallResponse(HttpURLConnection connection) throws IOException {
        try {
            checkResponse(connection);
            return readBody(connection.getInputStream(), 16384);
        } finally {
            connection.disconnect();
        }
    }

    private static String readBody(InputStream stream, int limit) throws IOException {
        if (stream == null) throw new IOException("Missing server response");
        try (InputStream in = stream) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] bytes = new byte[1024];
            for (int n; (n = in.read(bytes)) >= 0;) {
                if (out.size() + n > limit) throw new IOException("Response too large");
                out.write(bytes, 0, n);
            }
            return out.toString("UTF-8");
        }
    }

    private static void withRetries(Request request) throws IOException {
        for (int attempt = 1; ; attempt++) {
            try {
                request.run();
                return;
            } catch (HttpError error) {
                if (error.code < 500 || attempt >= ATTEMPTS) {
                    throw error;
                }
            } catch (IOException error) {
                if (attempt >= ATTEMPTS) {
                    throw error;
                }
            }
            try {
                Thread.sleep(2_000L << attempt); // 4 s, 8 s, 16 s
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                throw new IOException("interrupted");
            }
        }
    }

    private void postPhoto(PhotoMultipart.Parts parts, File image) throws IOException {
        HttpURLConnection connection = open("/v1/photos", "POST");
        try {
            connection.setRequestProperty("Content-Type", parts.contentType);
            connection.setFixedLengthStreamingMode(parts.preamble.length + image.length() + parts.closing.length);
            connection.setDoOutput(true);
            try (OutputStream output = connection.getOutputStream(); InputStream input = new FileInputStream(image)) {
                output.write(parts.preamble);
                byte[] buffer = new byte[64 * 1024];
                int read;
                while ((read = input.read(buffer)) > 0) {
                    output.write(buffer, 0, read);
                }
                output.write(parts.closing);
            }
            expectOk(connection);
        } finally {
            connection.disconnect();
        }
    }

    private void putFile(String batch, File file, String sha256) throws IOException {
        HttpURLConnection connection = open("/v1/batches/" + encode(batch) + "/files/" + encode(file.getName()), "PUT");
        connection.setRequestProperty("Content-Type", "application/octet-stream");
        connection.setRequestProperty("X-Sha256", sha256);
        connection.setFixedLengthStreamingMode(file.length());
        connection.setDoOutput(true);
        try (OutputStream output = connection.getOutputStream(); InputStream input = new FileInputStream(file)) {
            byte[] buffer = new byte[64 * 1024];
            int read;
            while ((read = input.read(buffer)) > 0) {
                output.write(buffer, 0, read);
            }
        }
        expectOk(connection);
    }

    private HttpURLConnection open(String path, String method) throws IOException {
        HttpURLConnection connection = (HttpURLConnection) new URL(baseUrl + path).openConnection();
        if (!"https".equals(connection.getURL().getProtocol()) || connection.getURL().getUserInfo() != null) {
            throw new IOException("Expected HTTPS");
        }
        connection.setInstanceFollowRedirects(false);
        connection.setRequestMethod(method);
        connection.setConnectTimeout(CONNECT_TIMEOUT_MS);
        connection.setReadTimeout(READ_TIMEOUT_MS);
        connection.setRequestProperty("Authorization", "Bearer " + token);
        return connection;
    }

    private static void send(HttpURLConnection connection, byte[] body) throws IOException {
        connection.setFixedLengthStreamingMode(body.length);
        connection.setDoOutput(true);
        try (OutputStream output = connection.getOutputStream()) {
            output.write(body);
        }
    }

    private static void expectOk(HttpURLConnection connection) throws IOException {
        try {
            int code = connection.getResponseCode();
            if (code / 100 != 2) {
                throw new HttpError(code, "HTTP " + code + " " + readError(connection));
            }
            try (InputStream ignored = connection.getInputStream()) {
                // drain so the connection can be reused
            }
        } finally {
            connection.disconnect();
        }
    }

    private static String readError(HttpURLConnection connection) {
        try (InputStream error = connection.getErrorStream()) {
            if (error == null) {
                return "";
            }
            ByteArrayOutputStream bytes = new ByteArrayOutputStream();
            byte[] buffer = new byte[1024];
            int read;
            while ((read = error.read(buffer)) > 0 && bytes.size() < 2048) {
                bytes.write(buffer, 0, read);
            }
            return bytes.toString("UTF-8");
        } catch (IOException ignored) {
            return "";
        }
    }

    private static String encode(String value) {
        try {
            return URLEncoder.encode(value, "UTF-8").replace("+", "%20");
        } catch (IOException impossible) {
            throw new IllegalStateException(impossible);
        }
    }
}
