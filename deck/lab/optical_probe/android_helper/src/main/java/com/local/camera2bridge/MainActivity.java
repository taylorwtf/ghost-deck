package com.local.camera2bridge;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;

/**
 * Minimal launcher activity that requests {@code CAMERA} permission if needed
 * and starts {@link Camera2BridgeService}.
 *
 * <p>On rooted LineageOS 18.1 (TB-X704V), operators can also grant permission and
 * start the service headlessly via {@code adb shell pm grant} and
 * {@code adb shell am start-foreground-service}.
 */
public final class MainActivity extends Activity {

    private static final int REQ_CAMERA = 1001;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (Build.VERSION.SDK_INT >= 23
                && checkSelfPermission(Manifest.permission.CAMERA)
                        != PackageManager.PERMISSION_GRANTED) {
            if (savedInstanceState == null) {
                requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
            }
            return;
        }
        launchBridgeService();
        finish();
    }

    @Override
    public void onRequestPermissionsResult(
            int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_CAMERA) {
            launchBridgeService();
            finish();
        }
    }

    private void launchBridgeService() {
        Intent svc = new Intent(this, Camera2BridgeService.class);
        svc.setAction(Camera2BridgeService.ACTION_START);
        if (Build.VERSION.SDK_INT >= 26) {
            startForegroundService(svc);
        } else {
            startService(svc);
        }
    }
}
