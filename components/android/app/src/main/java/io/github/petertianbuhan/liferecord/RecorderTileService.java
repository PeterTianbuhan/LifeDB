package io.github.petertianbuhan.liferecord;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.service.quicksettings.Tile;
import android.service.quicksettings.TileService;

/** Quick-settings toggle. A tile tap counts as the user starting the app, so the microphone is allowed. */
public final class RecorderTileService extends TileService {
    @Override
    public void onStartListening() {
        super.onStartListening();
        updateTile();
    }

    @Override
    public void onClick() {
        super.onClick();
        if (RecorderService.running) {
            startService(RecorderService.intent(this, RecorderService.ACTION_STOP));
            updateTile(false);
            return;
        }
        if ((!Settings.enabled(this,"mic") && !Settings.enabled(this,"gps"))
            || (Settings.enabled(this,"mic") && checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
            || (Settings.enabled(this,"gps") && checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) != PackageManager.PERMISSION_GRANTED)) {
            openApp();
            return;
        }
        if (isSecure() && isLocked()) {
            unlockAndRun(this::start);
        } else {
            start();
        }
    }

    private void start() {
        startForegroundService(RecorderService.intent(this, RecorderService.ACTION_START));
        updateTile(true);
    }

    private void openApp() {
        Intent intent = new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startActivityAndCollapse(PendingIntent.getActivity(this, 0, intent, PendingIntent.FLAG_IMMUTABLE));
        } else {
            startActivityAndCollapseLegacy(intent);
        }
    }

    @SuppressLint("StartActivityAndCollapseDeprecated") // Android 12-13 only have the Intent version
    @SuppressWarnings("deprecation")
    private void startActivityAndCollapseLegacy(Intent intent) {
        startActivityAndCollapse(intent);
    }

    private void updateTile() {
        updateTile(RecorderService.running);
    }

    private void updateTile(boolean running) {
        Tile tile = getQsTile();
        if (tile == null) {
            return;
        }
        tile.setState(running ? Tile.STATE_ACTIVE : Tile.STATE_INACTIVE);
        tile.setLabel(getString(R.string.tile_label));
        tile.setSubtitle(getString(running ? R.string.tile_on : R.string.tile_off));
        tile.updateTile();
    }
}
