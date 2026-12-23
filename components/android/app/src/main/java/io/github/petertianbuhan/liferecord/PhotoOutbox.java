package io.github.petertianbuhan.liferecord;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.UUID;

/**
 * Photos waiting to be uploaded. {@code name} is written last, so a crash mid-copy
 * leaves a directory that {@link #pending()} drops instead of uploading.
 *
 * Layout: photo-outbox/id/image, photo-outbox/id/note, photo-outbox/id/name.
 */
final class PhotoOutbox {
    private static final Object LOCK = new Object();

    static final class TooLarge extends IOException {
        TooLarge() {
            super("too large");
        }
    }

    static final class Item {
        final File directory;
        final File image;
        final String name;
        final String note;

        Item(File directory, File image, String name, String note) {
            this.directory = directory;
            this.image = image;
            this.name = name;
            this.note = note;
        }
    }

    private final File root;

    PhotoOutbox(File root) {
        this.root = root;
    }

    static File directory(File appRoot) {
        return new File(appRoot, "photo-outbox");
    }

    /** Copies {@code in}. Throws {@link TooLarge} without keeping the file when it passes 20 MB. */
    Item enqueue(String name, String note, InputStream in) throws IOException {
        synchronized (LOCK) {
            String id = String.format(Locale.ROOT, "%013d-%s",
                    System.currentTimeMillis(), UUID.randomUUID().toString().substring(0, 4));
            File dir = new File(root, id);
            if (!dir.mkdirs() && !dir.isDirectory()) {
                throw new IOException("cannot create " + dir);
            }
            File image = new File(dir, "image");
            try {
                long total = copyCapped(in, image);
                if (total == 0L) {
                    throw new IOException("empty");
                }
                String storedNote = note == null ? "" : note.trim();
                if (storedNote.length() > PhotoMultipart.MAX_NOTE) {
                    storedNote = storedNote.substring(0, PhotoMultipart.MAX_NOTE);
                }
                write(new File(dir, "note"), storedNote);
                write(new File(dir, "name"), PhotoMultipart.fileName(name));
            } catch (IOException error) {
                deleteRecursively(dir);
                throw error;
            }
            return read(dir);
        }
    }

    /** Oldest first. Directories left incomplete by a crash are removed. */
    List<Item> pending() {
        synchronized (LOCK) {
            List<Item> ready = new ArrayList<>();
            File[] dirs = root.listFiles(File::isDirectory);
            if (dirs == null) {
                return ready;
            }
            Arrays.sort(dirs, (a, b) -> a.getName().compareTo(b.getName()));
            for (File dir : dirs) {
                if (!new File(dir, "image").isFile() || !new File(dir, "name").isFile()) {
                    deleteRecursively(dir);
                    continue;
                }
                try {
                    ready.add(read(dir));
                } catch (IOException error) {
                    deleteRecursively(dir);
                }
            }
            return ready;
        }
    }

    void delete(Item item) {
        synchronized (LOCK) {
            deleteRecursively(item.directory);
        }
    }

    private static Item read(File dir) throws IOException {
        return new Item(dir, new File(dir, "image"),
                readText(new File(dir, "name"), 200),
                readText(new File(dir, "note"), PhotoMultipart.MAX_NOTE));
    }

    private static long copyCapped(InputStream in, File image) throws IOException {
        long total = 0L;
        try (OutputStream output = new FileOutputStream(image)) {
            byte[] buffer = new byte[64 * 1024];
            int read;
            while ((read = in.read(buffer)) > 0) {
                total += read;
                if (total > PhotoMultipart.MAX_BYTES) {
                    throw new TooLarge();
                }
                output.write(buffer, 0, read);
            }
        }
        return total;
    }

    private static void write(File file, String text) throws IOException {
        try (OutputStream output = new FileOutputStream(file)) {
            output.write(text.getBytes(StandardCharsets.UTF_8));
        }
    }

    private static String readText(File file, int maxChars) throws IOException {
        byte[] bytes = java.nio.file.Files.readAllBytes(file.toPath());
        String text = new String(bytes, StandardCharsets.UTF_8);
        return text.length() > maxChars ? text.substring(0, maxChars) : text;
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
