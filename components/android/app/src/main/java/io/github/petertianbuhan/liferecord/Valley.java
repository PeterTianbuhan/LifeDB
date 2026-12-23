package io.github.petertianbuhan.liferecord;

import android.content.Context;
import android.content.res.Configuration;
import android.graphics.*;
import android.view.View;
import java.util.Random;

/** A fixed skyline. Only draw it again if the widget size changes. */
final class Valley extends View {
    final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.DITHER_FLAG);
    final boolean night;
    private Bitmap panel;
    Valley(Context context){
        super(context);
        night=(context.getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)==Configuration.UI_MODE_NIGHT_YES;
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
    }

    @Override protected void onSizeChanged(int w,int h,int oldW,int oldH){
        if(w<=0 || h<=0)return;
        panel=Bitmap.createBitmap(w,h,Bitmap.Config.ARGB_8888);
        Canvas c=new Canvas(panel);
        c.scale(w/360f,h/166f);
        int[] sky=night?new int[]{0xff101b3b,0xff294881,0xff937eb0,0xffffaf90}:new int[]{0xff9dd6e0,0xffd3eae7,0xffffe5c1,0xffffce9f};
        p.setShader(new LinearGradient(120,0,130,126,sky,new float[]{0,.45f,.79f,1},Shader.TileMode.CLAMP));
        c.drawRect(0,0,360,166,p);p.setShader(null);
        Random r=new Random(11);
        if(night){
            for(int i=0;i<200;i++){
                float x=r.nextFloat()*360,y=r.nextFloat()*83;
                if(x<176 && y>12)continue;
                float a=r.nextFloat();p.setColor(Color.argb((int)(190*a)+50,240,247,255));
                c.drawCircle(x,y,.14f+a*a*.55f,p);
            }
            for(int i=0;i<3;i++){
                float x=197+56*i,y=new int[]{45,17,29}[i];
                p.setColor(0xbfffffff);p.setStrokeWidth(.65f);
                c.drawLine(x-1.7f,y,x+1.7f,y,p);c.drawLine(x,y-2.4f,x,y+2.4f,p);
            }
        }
        c.save();c.translate(265,53);c.scale(1,166f*w/(360f*h));
        p.setShader(new RadialGradient(0,0,77,new int[]{0xaaffedd3,0x44ffefdd,0x00fff6f4},new float[]{0,.32f,1},Shader.TileMode.CLAMP));
        c.drawCircle(0,0,77,p);p.setShader(null);
        p.setColor(night?0xfffff8ed:0xfffffcdb);c.drawCircle(0,0,night?15:22,p);
        c.restore();
        int[] colors=night?new int[]{0xff56679b,0xff344c83,0xff253c6c,0xff142953,0xff0b1a37}:new int[]{0xff93bebe,0xff69a7ad,0xff43888d,0xff27696f,0xff143f49};
        ridge(c,colors[0],r,90,86,89,82,88,84,86,80,87,83,82,69,64,75,57,67,71,61,56);
        ridge(c,colors[1],r,101,100,98,95,91,85,94,98,88,84,75,82,89,84,77,69,66,64,71);
        ridge(c,colors[2],r,95,87,86,88,94,102,100,98,95,90,92,100,95,90,93,81,72,78,70);
        p.setShader(new LinearGradient(0,105,0,167,night?0xff8197d0:0xffe5f5f9,colors[2],Shader.TileMode.CLAMP));
        c.drawRect(0,105,360,166,p);p.setShader(null);
        for(int i=0;i<160;i++){
            float x=(float)r.nextGaussian()*6+265,y=r.nextFloat()*47+105;
            p.setColor(Color.argb(40+r.nextInt(123),255,246,227));p.setStrokeWidth(.4f);
            c.drawLine(x-2,y,x+2+r.nextFloat()*6,y,p);
        }
        ridge(c,colors[3],r,91,92,91,94,92,98,101,108,109,111,115,118,123,125,130,129,126,120,117);
        pinebank(c,colors[3],r,240,360,116,85,10);
        pinebank(c,colors[4],r,118,360,170,98,22);
        pinebank(c,colors[4],r,0,216,101,174,17);
        p.setShader(new LinearGradient(0,0,204,0,night?0x50202c50:0x65dcf0ff,0x00000000,Shader.TileMode.CLAMP));
        c.drawRect(0,0,360,166,p);p.setShader(null);
    }

    private void ridge(Canvas c,int color,Random r,float... peaks){
        p.setColor(color);
        Path path=new Path();path.moveTo(0,166);
        for(int x=0;x<360;x++){
            float u=x*(peaks.length-1)/360f;int i=(int)u;
            float v=peaks[i]+(peaks[i+1]-peaks[i])*(u-i);
            path.lineTo(x,v+(float)(Math.sin(x*.3)*.78+Math.sin(x*.115)*1.24)+r.nextFloat()*1.4f);
        }
        path.lineTo(360,peaks[peaks.length-1]);path.lineTo(360,166);path.close();c.drawPath(path,p);
    }
    private void pinebank(Canvas c,int color,Random r,int from,int to,int y1,int y2,int height){
        p.setColor(color);
        Path trees=new Path();
        for(float x=from;x<=to;x+=.8f){
            float y=y1+(y2-y1)*(x-from)/(to-from)+(float)Math.sin(x*.088f)*2;
            c.drawRect(x,y,x+1.1f,168,p);
            float h=(.16f+r.nextFloat()*.84f)*height;
            if(y1>y2)h*=.15f+.85f*(x-from)/(to-from);
            for(int k=1;k<=3;k++){
                float bottom=y-h+(h+2)*k/3;
                trees.moveTo(x,bottom-h*.6f);trees.lineTo(x-h*.055f*k,bottom);
                trees.lineTo(x+h*.055f*k,bottom);trees.close();
            }
        }
        c.drawPath(trees,p);
    }
    @Override protected void onDraw(Canvas c){if(panel!=null)c.drawBitmap(panel,0,0,null);}
}
