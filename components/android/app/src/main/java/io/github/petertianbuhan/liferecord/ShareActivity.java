package io.github.petertianbuhan.liferecord;

import android.app.Activity;
import android.content.ClipData;
import android.content.Intent;
import android.database.Cursor;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.OpenableColumns;
import android.text.InputFilter;
import android.view.Gravity;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import java.io.IOException;
import java.io.InputStream;
import java.util.ArrayList;
import java.util.List;

/** Share-sheet target for pictures. Copies them into the outbox, then uploads in the background. */
public final class ShareActivity extends Activity {
    private final List<Uri> uris = new ArrayList<>();
    private EditText noteField;
    private TextView send;
    private boolean sending;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        uris.addAll(streams(getIntent()));
        if (uris.isEmpty()) {
            Toast.makeText(this, R.string.photo_none, Toast.LENGTH_SHORT).show();
            finish();
            return;
        }
        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);
        int pad = dp(20);
        column.setPadding(pad, pad, pad, pad);

        TextView title = new TextView(this);
        title.setText(R.string.photo_share_title);
        title.setTextSize(20);
        title.setTextColor(color(R.color.ink));
        column.addView(title);

        TextView count = new TextView(this);
        count.setText(getString(R.string.photo_share_count, uris.size()));
        count.setTextSize(14);
        count.setTextColor(color(R.color.ink_soft));
        count.setPadding(0, dp(4), 0, dp(12));
        column.addView(count);

        noteField = new EditText(this);
        noteField.setHint(R.string.photo_note_hint);
        noteField.setText(prefill(getIntent()));
        noteField.setFilters(new InputFilter[]{new InputFilter.LengthFilter(PhotoMultipart.MAX_NOTE)});
        noteField.setMinLines(2);
        noteField.setMaxLines(4);
        noteField.setImeOptions(EditorInfo.IME_ACTION_DONE);
        noteField.setTextColor(color(R.color.ink));
        noteField.setHintTextColor(color(R.color.ink_faint));
        noteField.setBackgroundColor(color(R.color.field));
        noteField.setPadding(dp(12), dp(10), dp(12), dp(10));
        column.addView(noteField);

        send = new TextView(this);
        send.setText(R.string.photo_send);
        send.setGravity(Gravity.CENTER);
        send.setTextSize(17);
        send.setTextColor(color(R.color.ink));
        send.setPadding(dp(16), dp(12), dp(16), dp(12));
        GradientDrawable background = new GradientDrawable();
        background.setColor(color(R.color.good_wash));
        background.setCornerRadius(dp(12));
        send.setBackground(background);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(16);
        send.setLayoutParams(params);
        send.setOnClickListener(v -> enqueue());
        column.addView(send);

        setContentView(column);
    }

    private void enqueue() {
        if (sending) {
            return;
        }
        sending = true;
        send.setEnabled(false);
        String note = noteField.getText().toString().trim();
        List<Uri> batch = new ArrayList<>(uris);
        new Thread(() -> copyAndStart(batch, note), "liferecord-share").start();
    }

    private void copyAndStart(List<Uri> batch, String note) {
        PhotoOutbox outbox = new PhotoOutbox(PhotoOutbox.directory(Outbox.root(this)));
        int queued = 0;
        int tooBig = 0;
        for (Uri uri : batch) {
            try (InputStream in = getContentResolver().openInputStream(uri)) {
                if (in == null) {
                    continue;
                }
                outbox.enqueue(displayName(uri), note, in);
                queued++;
            } catch (PhotoOutbox.TooLarge error) {
                tooBig++;
            } catch (IOException | SecurityException error) {
                // skip this one; the others can still go
            }
        }
        int saved = queued;
        int oversized = tooBig;
        runOnUiThread(() -> {
            if (oversized > 0) {
                Toast.makeText(this, R.string.photo_too_big, Toast.LENGTH_LONG).show();
            }
            if (saved == 0) {
                Toast.makeText(this, R.string.photo_none, Toast.LENGTH_SHORT).show();
                finish();
                return;
            }
            if (!Settings.serverConfigured(this)) {
                Toast.makeText(this, R.string.upload_not_configured, Toast.LENGTH_LONG).show();
                finish();
                return;
            }
            Toast.makeText(this, R.string.photo_queued, Toast.LENGTH_SHORT).show();
            try {
                PhotoUploadService.start(this);
            } catch (IllegalStateException error) {
                // The screen was already gone. The files stay queued for the next open.
            }
            finish();
        });
    }

    private String displayName(Uri uri) {
        try (Cursor cursor = getContentResolver().query(
                uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (cursor != null && cursor.moveToFirst() && !cursor.isNull(0)) {
                String name = cursor.getString(0);
                if (name != null && !name.isEmpty()) {
                    return name;
                }
            }
        } catch (RuntimeException ignored) {
            // fall through to the path
        }
        String last = uri.getLastPathSegment();
        return last == null || last.isEmpty() ? "photo.jpg" : last;
    }

    private static List<Uri> streams(Intent intent) {
        List<Uri> found = new ArrayList<>();
        if (intent == null) {
            return found;
        }
        if (Intent.ACTION_SEND.equals(intent.getAction())) {
            Uri one = stream(intent);
            if (one != null) {
                found.add(one);
            }
        } else if (Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) {
            ArrayList<Uri> many = streamsExtra(intent);
            if (many != null) {
                for (Uri uri : many) {
                    if (uri != null) {
                        found.add(uri);
                    }
                }
            }
        }
        if (found.isEmpty() && intent.getClipData() != null) {
            ClipData clip = intent.getClipData();
            for (int i = 0; i < clip.getItemCount(); i++) {
                Uri uri = clip.getItemAt(i).getUri();
                if (uri != null) {
                    found.add(uri);
                }
            }
        }
        return found;
    }

    private static String prefill(Intent intent) {
        String text = intent.getStringExtra(Intent.EXTRA_TEXT);
        if (text != null && !text.trim().isEmpty()) {
            return text.trim();
        }
        String subject = intent.getStringExtra(Intent.EXTRA_SUBJECT);
        return subject == null ? "" : subject.trim();
    }

    @SuppressWarnings("deprecation")
    private static Uri stream(Intent intent) {
        if (Build.VERSION.SDK_INT >= 33) {
            return intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri.class);
        }
        return intent.getParcelableExtra(Intent.EXTRA_STREAM);
    }

    @SuppressWarnings("deprecation")
    private static ArrayList<Uri> streamsExtra(Intent intent) {
        if (Build.VERSION.SDK_INT >= 33) {
            return intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri.class);
        }
        return intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
    }

    private int color(int id) {
        return getColor(id);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
