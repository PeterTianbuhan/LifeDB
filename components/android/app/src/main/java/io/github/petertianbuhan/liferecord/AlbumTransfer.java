package io.github.petertianbuhan.liferecord;

import android.content.*;
import android.database.Cursor;
import android.net.*;
import android.provider.MediaStore;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.SecureRandom;
import java.util.*;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManagerFactory;
import java.util.function.BooleanSupplier;
import javax.crypto.*;
import javax.crypto.spec.*;
import javax.net.ssl.HttpsURLConnection;
import org.json.*;

final class AlbumTransfer {
    static final int BLOCK=8*1024*1024;
    static final String[] COLS=("_id:_size:date_modified:relative_path:_display_name:datetaken:date_added:width:height:"+
        "orientation:duration:is_favorite:mime_type:bucket_id:generation_modified").split(":");
    final Context c;
    final SharedPreferences prefs;
    final BooleanSupplier stop;
    final JSONObject config;
    final SecureRandom random=new SecureRandom();
    final byte[] secret,aes;
    final ConnectivityManager network;
    final Network wifi;
    final Mac signer=Mac.getInstance("HmacSHA256");

    final boolean manual;
    private SSLSocketFactory trusted;
    private String endpoint, directToken;
    private int directParts, relayParts;
    private long lastPowerCheck;

    static final class Wait extends IOException{Wait(String message){super(message);}}
    static String hex(byte[] a){
        char[] digits="0123456789abcdef".toCharArray();
        StringBuilder b=new StringBuilder();
        for(byte x:a)b.append(digits[(x&255)>>4]).append(digits[x&15]);return b.toString();
    }
    byte[] sign(String s){return signer.doFinal(s.getBytes(StandardCharsets.UTF_8));}
    AlbumTransfer(Context context,SharedPreferences p,BooleanSupplier halt,boolean manual)throws Exception{
        this.manual=manual;
        c=context;prefs=p;stop=halt;
        config=new JSONObject(new String(Files.readAllBytes(AlbumJob.pairing(c).toPath()),StandardCharsets.UTF_8));
        String k=config.getString("key");
        secret=new byte[32];
        for(int i=0;i<32;i++)secret[i]=(byte)Integer.parseInt(k.substring(2*i,2*i+2),16);
        signer.init(new SecretKeySpec(secret,"HmacSHA256"));
        aes=sign("encryption-v1");
        network=c.getSystemService(ConnectivityManager.class);
        wifi=network.getActiveNetwork();check();
    }
    // The direct endpoint has its own pinned TLS trust root. No cloud token ever goes there.
    private void direct() throws Exception {
        File file=new File(c.getNoBackupFilesDir(),"album-direct.json");
        if(!file.isFile())return;
        JSONObject cfg=new JSONObject(new String(Files.readAllBytes(file.toPath()),StandardCharsets.UTF_8));
        String host=cfg.getString("host");
        if(!host.matches("100\\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\\.\\d{1,3}\\.\\d{1,3}"))return;
        byte[] der=android.util.Base64.decode(cfg.getString("cert"),android.util.Base64.DEFAULT);
        KeyStore ks=KeyStore.getInstance(KeyStore.getDefaultType());
        ks.load(null,null);
        ks.setCertificateEntry("backup-host",CertificateFactory.getInstance("X.509")
                .generateCertificate(new ByteArrayInputStream(der)));
        TrustManagerFactory tm=TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tm.init(ks);
        SSLContext tls=SSLContext.getInstance("TLS");
        tls.init(null,tm.getTrustManagers(),null);
        trusted=tls.getSocketFactory();
        directToken=hex(sign("direct-upload-v1"));
        endpoint="https://"+host+":"+cfg.getInt("port")+"/v1/album/";
    }

    void check()throws Exception{
        if(stop.getAsBoolean() || !AlbumJob.active(c))throw new Wait("已暂停");
        NetworkCapabilities caps=wifi==null?null:network.getNetworkCapabilities(wifi);
        if(caps==null||!wifi.equals(network.getActiveNetwork()))throw new Wait("等候 Wi-Fi 连接");
        long now=android.os.SystemClock.elapsedRealtime();
        if (manual || now-lastPowerCheck>1000 || lastPowerCheck==0) {
            if(!AlbumPolicy.canSend(true,manual,manual||AlbumJob.charging(c),
                   caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI),
                   caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)))
                throw new Wait(AlbumJob.wifi(caps)?"等待充电":"等候 Wi-Fi 连接");
            lastPowerCheck=now;
        } else if(!AlbumJob.wifi(caps))throw new Wait("等候 Wi-Fi 连接");
    }

    byte[] request(String name,byte[] body)throws Exception{
        check();
        if(endpoint!=null){
            try{
                byte[] data=send(name,body,true);
                if(body!=null)directParts++;
                return data;
            }catch(IOException ex){
                // Re-use the identical AES-GCM frame on failure; a repeated PUT is idempotent.
                check();
                endpoint=null;
                info("电脑暂不可达，改用加密中转");
            }
        }
        byte[] data=send(name,body,false);
        if(body!=null)relayParts++;
        return data;
    }

    private byte[] send(String path,byte[] body,boolean direct)throws Exception{
        String base=direct?endpoint:config.getString("url");
        HttpsURLConnection conn=(HttpsURLConnection)wifi.openConnection(new URL(base+path),java.net.Proxy.NO_PROXY);
        try{
            if(direct)conn.setSSLSocketFactory(trusted);
            conn.setInstanceFollowRedirects(false);conn.setUseCaches(false);
            conn.setRequestProperty("Authorization","Bearer "+(direct?directToken:config.getString("push")));
            conn.setConnectTimeout(direct?3500:20000);
            conn.setReadTimeout(direct?(body==null?8000:60000):55000);
            if(body!=null){
                conn.setDoOutput(true);conn.setRequestMethod("PUT");conn.setFixedLengthStreamingMode(body.length);
                conn.setRequestProperty("Content-Type","application/octet-stream");
                try(OutputStream out=conn.getOutputStream()){
                    for(int i=0;i<body.length;i+=131072){check();out.write(body,i,Math.min(131072,body.length-i));}
                }
            }
            int status=conn.getResponseCode();
            if(status==507)throw new Wait("中转已满，等待电脑接收");
            if(status!=200 && status!=201)throw new Wait("稍后将重试 · HTTP "+status);
            try(InputStream in=conn.getInputStream()){
                ByteArrayOutputStream out=new ByteArrayOutputStream();
                byte[] buf=new byte[16384];int n;
                while((n=in.read(buf))>=0){if(out.size()+n>16*1024*1024)throw new IOException();out.write(buf,0,n);}
                return out.toByteArray();
            }
        }finally{conn.disconnect();}
    }
    static Set<String> set(JSONArray a)throws Exception{
        Set<String> s=new HashSet<>();
        for(int i=0;i<a.length();i++)s.add(a.getString(i));return s;
    }
    byte[] encrypt(String name,byte[] header,byte[] data)throws Exception{
        byte[] iv=new byte[12];random.nextBytes(iv);
        Cipher cipher=Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE,new SecretKeySpec(aes,"AES"),new GCMParameterSpec(128,iv));
        cipher.updateAAD(name.getBytes(StandardCharsets.US_ASCII));
        ByteArrayOutputStream out=new ByteArrayOutputStream();
        out.write(iv);out.write(cipher.update(header));out.write(cipher.doFinal(data));return out.toByteArray();
    }
    void info(String s){prefs.edit().putString("info",s).apply();}
    void copy()throws Exception{
        info("正在连接备份设备");
        try{direct();}catch(Exception invalid){endpoint=null;}
        JSONObject receipts=new JSONObject(new String(request("status",null),StandardCharsets.UTF_8));
        Set<String> done=set(receipts.getJSONArray("done")),queued=set(receipts.getJSONArray("parts"));
        int total=0,verified=0,failed=0;
        int expected=0;
        for(String kind:new String[]{"images","video"}){
            Uri base=kind.equals("images")?MediaStore.Images.Media.getContentUri("external_primary"):MediaStore.Video.Media.getContentUri("external_primary");
            try(Cursor cursor=c.getContentResolver().query(base,new String[]{"_id"},"is_pending=0 AND is_trashed=0 AND _size>0",null,null)){
                if(cursor==null)throw new IOException();
                expected+=cursor.getCount();
            }
        }
        prefs.edit().putInt("total", expected).apply();
        info("正在核对电脑回执");
        for(String kind:new String[]{"images","video"}){
            Uri base=kind.equals("images")?MediaStore.Images.Media.getContentUri("external_primary"):MediaStore.Video.Media.getContentUri("external_primary");
            try(Cursor cursor=c.getContentResolver().query(base,COLS,"is_pending=0 AND is_trashed=0 AND _size>0",null,"_id ASC")){
                if(cursor==null)throw new IOException();
                while(cursor.moveToNext()){
                    long id=cursor.getLong(0),size=cursor.getLong(1),stamp=cursor.getLong(2);
                    total++;
                    String v=kind+"-"+id+"-"+size+"-"+stamp;
                    if(done.contains(hex(sign("done:"+v)))){verified++;continue;}
                    String tag=hex(sign("id:"+v));
                    JSONObject item=new JSONObject().put("kind",kind).put("id",id).put("size",size).put("stamp",stamp)
                       .put("path",cursor.getString(3)+cursor.getString(4));
                    JSONArray meta=new JSONArray();
                    for(int i=5;i<COLS.length;i++)meta.put(cursor.isNull(i)?JSONObject.NULL:cursor.getString(i));
                    byte[] head=(item.put("meta",meta).toString()+"\n").getBytes(StandardCharsets.UTF_8);
                    Uri src=MediaStore.setRequireOriginal(ContentUris.withAppendedId(base,id));
                    try(android.os.ParcelFileDescriptor fd=c.getContentResolver().openFileDescriptor(src,"r")){
                        if(fd==null||fd.getStatSize()!=size){failed++;continue;}
                        try(FileInputStream in=new FileInputStream(fd.getFileDescriptor())){
                            boolean archived=false;
                            for(int i=0;(long)i*BLOCK<size;i++){
                                String name=tag+"."+String.format(Locale.ROOT,"%06d",i);
                                if(queued.contains(name))continue;
                                check();
                                byte[] data=new byte[(int)Math.min(BLOCK,size-(long)i*BLOCK)];
                                in.getChannel().position((long)i*BLOCK);
                                new DataInputStream(in).readFully(data);
                                info((endpoint!=null?"直传电脑":"加密中转")+" · 第 "+(total)+" / "+expected+" 项");
                                byte[] ack=request(name,encrypt(name,head,data));
                                if(ack.length>0 && endpoint!=null &&
                                       "saved".equals(new JSONObject(new String(ack,StandardCharsets.UTF_8)).optString("state"))){
                                    archived=true;
                                    break;
                                }
                            }
                            if(archived)verified++;
                            prefs.edit().putInt("verified",verified).apply();
                        }
                    }catch(FileNotFoundException|SecurityException|UnsupportedOperationException ex){failed++;}
                }
            }
        }
        String route=directParts>0 && relayParts>0?"直传及中转":
                directParts>0?"直传电脑":relayParts>0?"加密中转":endpoint!=null?"电脑核对":"中转核对";
        long now=System.currentTimeMillis();
        prefs.edit().putInt("verified",verified).putInt("total",total).putLong("last_check",now)
                .putBoolean("pending",verified<total).putString("route",route).apply();
        info((verified==total?"电脑已确认全部原件":failed>0?failed+" 项原件暂不可读":"等待电脑确认 "+(total-verified)+" 项"));
    }
}
