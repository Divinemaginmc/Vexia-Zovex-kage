package dev.vexia.zovex;

import android.Manifest;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.speech.tts.Voice;
import com.getcapacitor.JSObject;
import com.getcapacitor.PermissionState;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.json.JSONArray;
import org.json.JSONObject;
import java.util.concurrent.ExecutionException;
import com.google.mlkit.genai.common.DownloadCallback;
import com.google.mlkit.genai.common.FeatureStatus;
import com.google.mlkit.genai.common.GenAiException;
import com.google.mlkit.genai.prompt.Candidate;
import com.google.mlkit.genai.prompt.Content;
import com.google.mlkit.genai.prompt.GenerateContentRequest;
import com.google.mlkit.genai.prompt.GenerateContentResponse;
import com.google.mlkit.genai.prompt.Generation;
import com.google.mlkit.genai.prompt.java.GenerativeModelFutures;
import com.google.mlkit.genai.prompt.TextPart;

/**
 * ZovexBridge — native Android voice for the Zovex WebView.
 *
 * Text-to-speech uses the phone's installed TTS engines/voice packs
 * (Google Speech Services, Samsung TTS, eSpeak, RHVoice, ...), so it
 * works fully offline with zero APK bloat. Speech recognition uses the
 * platform SpeechRecognizer with partial results for barge-in.
 *
 * JS contract (window.Capacitor.Plugins.ZovexBridge):
 *   getVoices()                       -> { voices:[{name,locale,networkRequired,quality}],
 *                                          engines:[{name,label}], currentEngine }
 *   speak({text,rate,pitch,voiceName})-> resolves when the utterance finishes
 *   stopSpeaking()                    -> stops TTS, resolves any pending speak()
 *   setVoice({voiceName})             -> remembers/applies the phone voice
 *   openTtsSettings()                 -> opens Android text-to-speech settings
 *   startListening({lang})            -> resolves once recognition starts
 *   stopListening()
 * Events: ttsStart, ttsDone, ttsError, partialTranscript, finalTranscript,
 *         listeningError, listeningEnd
 * Vision HTML vault (filesDir/zovex_vision/, traversal-checked):
 *   saveVisionHtml({name,html}), readVisionHtml({name}),
 *   listVisionHtml(), deleteVisionHtml({name})
 * On-device AI (experimental, ML Kit GenAI Prompt API over AICore / Gemini Nano):
 *   nanoStatus()                          -> { status, code } (available|downloadable|downloading|unavailable|error)
 *   nanoDownload()                        -> { started:true } (poll nanoStatus for progress)
 *   nanoGenerate({messages:[{role,text}]})-> { text }; rejects "NANO_NOTREADY:<status>" when model not ready
 */
@CapacitorPlugin(
    name = "ZovexBridge",
    permissions = { @Permission(alias = "mic", strings = { Manifest.permission.RECORD_AUDIO }) }
)
public class ZovexBridgePlugin extends Plugin implements TextToSpeech.OnInitListener {

    private TextToSpeech tts = null;
    private boolean ttsReady = false;
    private boolean ttsFailed = false;
    private String pendingVoicesCallId = null;
    private PluginCall pendingVoicesCall = null;
    private PluginCall pendingSpeakCall = null;
    private final Map<String, PluginCall> pendingUtterances = new HashMap<>();
    private String selectedVoiceName = "";
    private int utteranceCounter = 0;

    private SpeechRecognizer recognizer = null;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    @Override
    public void load() {
        super.load();
        initTts();
    }

    private void initTts() {
        if (tts != null || ttsFailed) return;
        Context ctx = getContext();
        if (ctx == null) return;
        tts = new TextToSpeech(ctx, this);
        tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
            @Override
            public void onStart(String utteranceId) {
                JSObject data = new JSObject();
                data.put("utteranceId", utteranceId);
                notifyListeners("ttsStart", data);
            }

            @Override
            public void onDone(String utteranceId) {
                JSObject data = new JSObject();
                data.put("utteranceId", utteranceId);
                notifyListeners("ttsDone", data);
                settleUtterance(utteranceId, true);
            }

            @Override
            @SuppressWarnings("deprecation")
            public void onError(String utteranceId) {
                JSObject data = new JSObject();
                data.put("utteranceId", utteranceId);
                data.put("message", "Text-to-speech engine reported an error");
                notifyListeners("ttsError", data);
                settleUtterance(utteranceId, false);
            }
        });
    }

    private synchronized void settleUtterance(String utteranceId, boolean success) {
        PluginCall call = pendingUtterances.remove(utteranceId);
        if (call != null) {
            if (success) {
                JSObject data = new JSObject();
                data.put("ok", true);
                call.resolve(data);
            } else {
                call.reject("Text-to-speech utterance failed");
            }
        }
    }

    @Override
    public void onInit(int status) {
        if (status == TextToSpeech.SUCCESS) {
            ttsReady = true;
            ttsFailed = false;
            if (pendingVoicesCall != null) {
                PluginCall call = pendingVoicesCall;
                pendingVoicesCall = null;
                pendingVoicesCallId = null;
                sendVoices(call);
            }
            if (pendingSpeakCall != null) {
                PluginCall call = pendingSpeakCall;
                pendingSpeakCall = null;
                startSpeak(call);
            }
        } else {
            ttsReady = false;
            ttsFailed = true;
            if (pendingVoicesCall != null) {
                pendingVoicesCall.reject("Android text-to-speech is not available on this device");
                pendingVoicesCall = null;
                pendingVoicesCallId = null;
            }
            if (pendingSpeakCall != null) {
                pendingSpeakCall.reject("Android text-to-speech is not available on this device");
                pendingSpeakCall = null;
            }
        }
    }

    private Voice findVoice(String name) {
        if (tts == null || name == null || name.isEmpty()) return null;
        try {
            Set<Voice> voices = tts.getVoices();
            if (voices != null) {
                for (Voice v : voices) {
                    if (name.equals(v.getName())) return v;
                }
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private void sendVoices(PluginCall call) {
        JSObject result = new JSObject();
        JSONArray voicesArray = new JSONArray();
        try {
            Set<Voice> voices = tts.getVoices();
            if (voices != null) {
                for (Voice v : voices) {
                    JSObject item = new JSObject();
                    item.put("name", v.getName());
                    item.put("locale", v.getLocale() != null ? v.getLocale().toLanguageTag() : "");
                    item.put("networkRequired", v.isNetworkConnectionRequired());
                    item.put("quality", v.getQuality());
                    voicesArray.put(item);
                }
            }
        } catch (Exception ignored) {
        }
        result.put("voices", voicesArray);

        JSONArray enginesArray = new JSONArray();
        try {
            List<TextToSpeech.EngineInfo> engines = tts.getEngines();
            if (engines != null) {
                for (TextToSpeech.EngineInfo e : engines) {
                    JSObject item = new JSObject();
                    item.put("name", e.name);
                    item.put("label", e.label);
                    enginesArray.put(item);
                }
            }
        } catch (Exception ignored) {
        }
        result.put("engines", enginesArray);

        String current = "";
        try {
            current = tts.getDefaultEngine() != null ? tts.getDefaultEngine() : "";
        } catch (Exception ignored) {
        }
        result.put("currentEngine", current);
        call.resolve(result);
    }

    @PluginMethod
    public void getVoices(PluginCall call) {
        initTts();
        if (tts == null || ttsFailed) {
            call.reject("Android text-to-speech is not available on this device");
            return;
        }
        if (ttsReady) {
            sendVoices(call);
        } else {
            pendingVoicesCall = call;
            pendingVoicesCallId = call.getCallbackId();
        }
    }

    private void startSpeak(PluginCall call) {
        String text = call.getString("text");
        if (text == null || text.trim().isEmpty()) {
            call.reject("Nothing to speak");
            return;
        }
        float rate = 1.0f;
        Float rateVal = call.getFloat("rate");
        if (rateVal != null) rate = rateVal.floatValue();
        float pitch = 1.0f;
        Float pitchVal = call.getFloat("pitch");
        if (pitchVal != null) pitch = pitchVal.floatValue();
        rate = Math.max(0.5f, Math.min(2.0f, rate));
        pitch = Math.max(0.5f, Math.min(2.0f, pitch));

        String voiceName = call.getString("voiceName");
        if (voiceName == null || voiceName.isEmpty()) voiceName = selectedVoiceName;
        if (voiceName != null && !voiceName.isEmpty()) {
            Voice voice = findVoice(voiceName);
            if (voice != null) {
                try { tts.setVoice(voice); } catch (Exception ignored) {}
            }
        }

        tts.setSpeechRate(rate);
        tts.setPitch(pitch);

        utteranceCounter++;
        String utteranceId = "zovex_" + utteranceCounter + "_" + System.currentTimeMillis();
        Bundle params = new Bundle();
        params.putString(TextToSpeech.Engine.KEY_PARAM_UTTERANCE_ID, utteranceId);
        synchronized (pendingUtterances) {
            pendingUtterances.put(utteranceId, call);
        }
        int result = tts.speak(text, TextToSpeech.QUEUE_ADD, params, utteranceId);
        if (result == TextToSpeech.ERROR) {
            synchronized (pendingUtterances) {
                pendingUtterances.remove(utteranceId);
            }
            call.reject("Text-to-speech engine refused the utterance");
        }
    }

    @PluginMethod
    public void speak(PluginCall call) {
        initTts();
        if (tts == null || ttsFailed) {
            call.reject("Android text-to-speech is not available on this device");
            return;
        }
        if (!ttsReady) {
            pendingSpeakCall = call;
            return;
        }
        startSpeak(call);
    }

    @PluginMethod
    public void stopSpeaking(PluginCall call) {
        try {
            if (tts != null) tts.stop();
        } catch (Exception ignored) {
        }
        List<PluginCall> toSettle;
        synchronized (pendingUtterances) {
            toSettle = new ArrayList<>(pendingUtterances.values());
            pendingUtterances.clear();
        }
        for (PluginCall pending : toSettle) {
            JSObject data = new JSObject();
            data.put("ok", true);
            data.put("stopped", true);
            pending.resolve(data);
        }
        if (pendingSpeakCall != null) {
            JSObject data = new JSObject();
            data.put("ok", true);
            data.put("stopped", true);
            pendingSpeakCall.resolve(data);
            pendingSpeakCall = null;
        }
        JSObject result = new JSObject();
        result.put("ok", true);
        call.resolve(result);
    }

    @PluginMethod
    public void setVoice(PluginCall call) {
        String voiceName = call.getString("voiceName", "");
        selectedVoiceName = voiceName != null ? voiceName : "";
        if (ttsReady && !selectedVoiceName.isEmpty()) {
            Voice voice = findVoice(selectedVoiceName);
            if (voice != null) {
                try { tts.setVoice(voice); } catch (Exception ignored) {}
            }
        }
        JSObject result = new JSObject();
        result.put("ok", true);
        call.resolve(result);
    }

    @PluginMethod
    public void openTtsSettings(PluginCall call) {
        try {
            Intent intent = new Intent("android.settings.TTS_SETTINGS");
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            getContext().startActivity(intent);
            JSObject result = new JSObject();
            result.put("ok", true);
            call.resolve(result);
        } catch (Exception e) {
            call.reject("Could not open Android text-to-speech settings");
        }
    }

    /* ---------------- Speech recognition ---------------- */

    private String recognizerErrorMessage(int code) {
        switch (code) {
            case SpeechRecognizer.ERROR_AUDIO: return "Audio recording error";
            case SpeechRecognizer.ERROR_CLIENT: return "Speech recognizer client error";
            case SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS: return "Microphone permission missing";
            case SpeechRecognizer.ERROR_NETWORK: return "Network error while listening";
            case SpeechRecognizer.ERROR_NETWORK_TIMEOUT: return "Network timeout while listening";
            case SpeechRecognizer.ERROR_NO_MATCH: return "No speech heard";
            case SpeechRecognizer.ERROR_RECOGNIZER_BUSY: return "Speech recognizer is busy";
            case SpeechRecognizer.ERROR_SERVER: return "Speech recognizer server error";
            case SpeechRecognizer.ERROR_SPEECH_TIMEOUT: return "No speech detected";
            default: return "Speech recognition error " + code;
        }
    }

    private void notifyTranscript(String eventName, String text) {
        JSObject data = new JSObject();
        data.put("text", text != null ? text : "");
        notifyListeners(eventName, data);
    }

    private void beginListening(final PluginCall call, final String lang) {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                try {
                    Context ctx = getContext();
                    if (ctx == null) {
                        call.reject("No Android context for speech recognition");
                        return;
                    }
                    if (!SpeechRecognizer.isRecognitionAvailable(ctx)) {
                        JSObject data = new JSObject();
                        data.put("message", "Speech recognition is not available on this device");
                        notifyListeners("listeningError", data);
                        call.reject("Speech recognition is not available on this device");
                        return;
                    }
                    if (recognizer != null) {
                        try { recognizer.destroy(); } catch (Exception ignored) {}
                        recognizer = null;
                    }
                    recognizer = SpeechRecognizer.createSpeechRecognizer(ctx);
                    recognizer.setRecognitionListener(new RecognitionListener() {
                        @Override
                        public void onReadyForSpeech(Bundle params) {
                            notifyListeners("listeningReady", new JSObject());
                        }

                        @Override
                        public void onBeginningOfSpeech() {
                        }

                        @Override
                        public void onRmsChanged(float rmsdB) {
                        }

                        @Override
                        public void onBufferReceived(byte[] buffer) {
                        }

                        @Override
                        public void onEndOfSpeech() {
                        }

                        @Override
                        public void onError(int error) {
                            JSObject data = new JSObject();
                            data.put("code", error);
                            data.put("message", recognizerErrorMessage(error));
                            notifyListeners("listeningError", data);
                            notifyListeners("listeningEnd", new JSObject());
                        }

                        @Override
                        public void onResults(Bundle results) {
                            String text = "";
                            if (results != null) {
                                ArrayList<String> matches =
                                    results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                                if (matches != null && !matches.isEmpty()) text = matches.get(0);
                            }
                            notifyTranscript("finalTranscript", text);
                            notifyListeners("listeningEnd", new JSObject());
                        }

                        @Override
                        public void onPartialResults(Bundle partialResults) {
                            String text = "";
                            if (partialResults != null) {
                                ArrayList<String> matches =
                                    partialResults.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                                if (matches != null && !matches.isEmpty()) text = matches.get(0);
                            }
                            if (text != null && !text.isEmpty()) {
                                notifyTranscript("partialTranscript", text);
                            }
                        }

                        @Override
                        public void onEvent(int eventType, Bundle params) {
                        }
                    });

                    Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
                    intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL,
                        RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
                    intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, lang);
                    intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
                    intent.putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1);

                    recognizer.startListening(intent);
                    JSObject result = new JSObject();
                    result.put("ok", true);
                    call.resolve(result);
                } catch (Exception e) {
                    call.reject("Could not start speech recognition: " + e.getMessage());
                }
            }
        });
    }

    @PluginMethod
    public void startListening(PluginCall call) {
        String lang = call.getString("lang", "en-US");
        if (lang == null || lang.isEmpty()) lang = "en-US";
        PermissionState state = getPermissionState("mic");
        if (state == PermissionState.GRANTED) {
            beginListening(call, lang);
        } else {
            requestPermissionForAlias("mic", call, "micPermissionCallback");
        }
    }

    @PermissionCallback
    public void micPermissionCallback(PluginCall call) {
        PermissionState state = getPermissionState("mic");
        if (state == PermissionState.GRANTED) {
            String lang = call.getString("lang", "en-US");
            if (lang == null || lang.isEmpty()) lang = "en-US";
            beginListening(call, lang);
        } else {
            JSObject data = new JSObject();
            data.put("message", "Microphone permission denied");
            notifyListeners("listeningError", data);
            call.reject("Microphone permission denied");
        }
    }

    @PluginMethod
    public void stopListening(PluginCall call) {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                try {
                    if (recognizer != null) {
                        recognizer.stopListening();
                        recognizer.cancel();
                    }
                } catch (Exception ignored) {
                }
                notifyListeners("listeningEnd", new JSObject());
                JSObject result = new JSObject();
                result.put("ok", true);
                call.resolve(result);
            }
        });
    }


    /* ---------------- Vision HTML vault (zovex_vision/) ---------------- */

    private File visionDir() {
        File dir = new File(getContext().getFilesDir(), "zovex_vision");
        if (!dir.exists()) dir.mkdirs();
        return dir;
    }

    private File visionHtmlFile(String name) throws Exception {
        if (name == null || name.trim().isEmpty()) {
            throw new IllegalArgumentException("Missing file name");
        }
        String clean = name.trim();
        if (clean.contains("/") || clean.contains("\\") || clean.contains("..")) {
            throw new IllegalArgumentException("Invalid file name");
        }
        if (!clean.matches("[A-Za-z0-9._-]+") || !clean.toLowerCase().endsWith(".html")) {
            throw new IllegalArgumentException("File name must be a plain .html name");
        }
        File dir = visionDir();
        File file = new File(dir, clean);
        String dirPath = dir.getCanonicalPath();
        String filePath = file.getCanonicalPath();
        if (!filePath.startsWith(dirPath + File.separator)) {
            throw new IllegalArgumentException("File escapes the vision vault");
        }
        return file;
    }

    @PluginMethod
    public void saveVisionHtml(PluginCall call) {
        try {
            String name = call.getString("name");
            String html = call.getString("html");
            if (html == null) {
                call.reject("Missing html");
                return;
            }
            File file = visionHtmlFile(name);
            byte[] bytes = html.getBytes(StandardCharsets.UTF_8);
            FileOutputStream fos = new FileOutputStream(file);
            try {
                fos.write(bytes);
                fos.flush();
            } finally {
                fos.close();
            }
            JSObject result = new JSObject();
            result.put("ok", true);
            result.put("file", file.getName());
            result.put("bytes", bytes.length);
            call.resolve(result);
        } catch (Exception e) {
            call.reject("saveVisionHtml failed: " + e.getMessage());
        }
    }

    @PluginMethod
    public void readVisionHtml(PluginCall call) {
        try {
            File file = visionHtmlFile(call.getString("name"));
            if (!file.exists()) {
                call.reject("Vision HTML not found: " + file.getName());
                return;
            }
            FileInputStream fis = new FileInputStream(file);
            ByteArrayOutputStream baos = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int read;
            try {
                while ((read = fis.read(buffer)) != -1) {
                    baos.write(buffer, 0, read);
                }
            } finally {
                fis.close();
            }
            byte[] bytes = baos.toByteArray();
            JSObject result = new JSObject();
            result.put("ok", true);
            result.put("name", file.getName());
            result.put("html", new String(bytes, StandardCharsets.UTF_8));
            result.put("bytes", bytes.length);
            call.resolve(result);
        } catch (Exception e) {
            call.reject("readVisionHtml failed: " + e.getMessage());
        }
    }

    @PluginMethod
    public void listVisionHtml(PluginCall call) {
        try {
            File dir = visionDir();
            File[] files = dir.listFiles();
            JSONArray entries = new JSONArray();
            if (files != null) {
                File[] htmlFiles = new File[files.length];
                int count = 0;
                for (File f : files) {
                    if (f.isFile() && f.getName().toLowerCase().endsWith(".html")) {
                        htmlFiles[count++] = f;
                    }
                }
                Arrays.sort(htmlFiles, 0, count, new Comparator<File>() {
                    @Override
                    public int compare(File a, File b) {
                        return Long.compare(b.lastModified(), a.lastModified());
                    }
                });
                for (int i = 0; i < count; i++) {
                    File f = htmlFiles[i];
                    JSObject item = new JSObject();
                    item.put("file", f.getName());
                    item.put("bytes", (int) Math.min(Integer.MAX_VALUE, f.length()));
                    item.put("modified", f.lastModified());
                    entries.put(item);
                }
            }
            JSObject result = new JSObject();
            result.put("ok", true);
            result.put("entries", entries);
            call.resolve(result);
        } catch (Exception e) {
            call.reject("listVisionHtml failed: " + e.getMessage());
        }
    }

    @PluginMethod
    public void deleteVisionHtml(PluginCall call) {
        try {
            File file = visionHtmlFile(call.getString("name"));
            boolean deleted = file.exists() && file.delete();
            JSObject result = new JSObject();
            result.put("ok", true);
            result.put("file", file.getName());
            result.put("deleted", deleted);
            call.resolve(result);
        } catch (Exception e) {
            call.reject("deleteVisionHtml failed: " + e.getMessage());
        }
    }

    private GenerativeModelFutures nanoFutures = null;

    private synchronized GenerativeModelFutures nanoFutures() {
        if (nanoFutures == null) {
            nanoFutures = GenerativeModelFutures.from(Generation.INSTANCE.getClient());
        }
        return nanoFutures;
    }

    private String nanoStatusName(int code) {
        if (code == FeatureStatus.AVAILABLE) return "available";
        if (code == FeatureStatus.DOWNLOADABLE) return "downloadable";
        if (code == FeatureStatus.DOWNLOADING) return "downloading";
        return "unavailable";
    }

    @PluginMethod
    public void nanoStatus(PluginCall call) {
        try {
            Integer code = nanoFutures().checkStatus().get();
            int c = code == null ? FeatureStatus.UNAVAILABLE : code.intValue();
            JSObject out = new JSObject();
            out.put("status", nanoStatusName(c));
            out.put("code", c);
            call.resolve(out);
        } catch (Exception e) {
            JSObject out = new JSObject();
            out.put("status", "error");
            out.put("message", String.valueOf(e.getMessage()));
            call.resolve(out);
        }
    }

    @PluginMethod
    public void nanoDownload(PluginCall call) {
        try {
            nanoFutures().download(new DownloadCallback() {
                @Override
                public void onDownloadStarted(long bytesDownloaded) {
                }

                @Override
                public void onDownloadProgress(long bytesDownloaded) {
                }

                @Override
                public void onDownloadCompleted() {
                }

                @Override
                public void onDownloadFailed(GenAiException e) {
                }
            });
            JSObject out = new JSObject();
            out.put("started", true);
            call.resolve(out);
        } catch (Exception e) {
            call.reject("nanoDownload failed: " + e.getMessage());
        }
    }

    @PluginMethod
    public void nanoGenerate(PluginCall call) {
        JSONArray turns = call.getArray("messages");
        if (turns == null || turns.length() == 0) {
            call.reject("No messages for on-device AI");
            return;
        }
        try {
            List<Content> history = new ArrayList<>();
            for (int i = 0; i < turns.length(); i++) {
                JSONObject turn = turns.optJSONObject(i);
                if (turn == null) continue;
                String text = turn.optString("text", "");
                if (text == null || text.trim().isEmpty()) continue;
                Content.Role role = "assistant".equals(turn.optString("role", "user"))
                    ? Content.Role.MODEL : Content.Role.USER;
                history.add(new Content.Builder().setRole(role).addPart(new TextPart(text)).build());
            }
            if (history.isEmpty()) {
                call.reject("Empty prompt for on-device AI");
                return;
            }
            Integer code = nanoFutures().checkStatus().get();
            if (code == null || code.intValue() != FeatureStatus.AVAILABLE) {
                int c = code == null ? FeatureStatus.UNAVAILABLE : code.intValue();
                call.reject("NANO_NOTREADY:" + nanoStatusName(c));
                return;
            }
            GenerateContentResponse resp = nanoFutures()
                .generateContent(new GenerateContentRequest.Builder(history).build()).get();
            String text = "";
            List<Candidate> candidates = resp.getCandidates();
            if (candidates != null && !candidates.isEmpty()) {
                text = candidates.get(0).getText();
            }
            JSObject out = new JSObject();
            out.put("text", text == null ? "" : text);
            call.resolve(out);
        } catch (Exception e) {
            Throwable cause = (e instanceof ExecutionException && e.getCause() != null) ? e.getCause() : e;
            call.reject(String.valueOf(cause.getMessage()));
        }
    }

    @Override
    protected void handleOnDestroy() {
        try {
            if (recognizer != null) {
                recognizer.destroy();
                recognizer = null;
            }
        } catch (Exception ignored) {
        }
        try {
            if (tts != null) {
                tts.stop();
                tts.shutdown();
                tts = null;
                ttsReady = false;
            }
        } catch (Exception ignored) {
        }
        super.handleOnDestroy();
    }
}
