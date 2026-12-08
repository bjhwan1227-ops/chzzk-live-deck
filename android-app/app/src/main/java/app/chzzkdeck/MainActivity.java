package app.chzzkdeck;

import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.webkit.CookieManager;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

/**
 * 치지직 방송 리모컨 — 독립 WebView 앱.
 *
 * 하는 일은 하나다. 저장된 서버 주소(웹 서버의 https URL)를 WebView로 띄운다.
 * 화면은 서버가 내려주므로, 서버 코드를 고쳐 배포하면 앱을 다시 설치하지 않아도
 * 다음 실행(또는 새로고침)에서 최신 화면이 뜬다.
 *
 * 서버 주소는 SharedPreferences에 저장한다. 처음 실행할 때 한 번 입력하고,
 * 오른쪽 위 작은 톱니(⚙)를 누르면 언제든 바꿀 수 있다.
 */
public class MainActivity extends Activity {

    private static final String PREFS = "deck_prefs";
    private static final String KEY_URL = "server_url";

    private static final int BG = 0xFF07090C;
    private static final int INK = 0xFFF4F7FA;
    private static final int DIM = 0xFF8A97A8;
    private static final int ACCENT = 0xFFFF3B4F;

    private SharedPreferences prefs;
    private String serverUrl = "";

    private FrameLayout root;
    private WebView web;
    private LinearLayout setupView;
    private EditText urlInput;
    private LinearLayout errorView;
    private TextView errorTitle;
    private TextView errorDetail;
    private ProgressBar bar;

    // Render 무료 플랜은 15분 놀면 잠들고, 첫 요청에서 깨어나는 데 30~60초가 걸린다.
    // 그동안 Render는 502 안내 페이지를 주거나 응답이 끊기므로, 기다릴 만큼 충분히(8초 간격 5회 ≈ 40초+) 다시 붙어 본다.
    private static final int MAX_AUTO_RETRY = 5;
    private static final long AUTO_RETRY_DELAY_MS = 8000;
    private int loadFailures = 0;
    private boolean retrying = false;
    private final Handler retryHandler = new Handler(Looper.getMainLooper());
    private Runnable retryRunnable;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // 방송 보면서 조작할 때 화면이 꺼지지 않게
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String saved = prefs.getString(KEY_URL, "");
        if (saved == null || saved.length() == 0) {
            saved = BuildConfig.DEFAULT_SERVER_URL == null ? "" : BuildConfig.DEFAULT_SERVER_URL;
        }
        serverUrl = saved == null ? "" : saved.trim();

        buildUi();

        if (serverUrl.length() == 0) {
            showSetup();
        } else {
            loadDeck();
        }
    }

    // ------------------------------------------------------------------ 화면 구성

    private int dp(float v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private void buildUi() {
        root = new FrameLayout(this);
        root.setBackgroundColor(BG);

        web = new WebView(this);
        FrameLayout.LayoutParams webLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT);
        root.addView(web, webLp);
        configureWeb();

        // 상단 로딩 바
        bar = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        bar.setMax(100);
        bar.setVisibility(View.GONE);
        FrameLayout.LayoutParams barLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(3));
        barLp.gravity = Gravity.TOP;
        root.addView(bar, barLp);

        // 오른쪽 위 작은 설정(⚙) 버튼 — 서버 주소 변경 / 길게 누르면 새로고침
        TextView gear = new TextView(this);
        gear.setText("⚙");
        gear.setTextColor(INK);
        gear.setTextSize(TypedValue.COMPLEX_UNIT_SP, 17);
        gear.setGravity(Gravity.CENTER);
        gear.setAlpha(0.38f);
        gear.setBackgroundColor(0x66000000);
        FrameLayout.LayoutParams gearLp = new FrameLayout.LayoutParams(dp(38), dp(38));
        gearLp.gravity = Gravity.TOP | Gravity.END;
        gearLp.setMargins(0, dp(28), dp(6), 0);
        gear.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                showSetup();
            }
        });
        gear.setOnLongClickListener(new View.OnLongClickListener() {
            @Override
            public boolean onLongClick(View v) {
                if (serverUrl.length() > 0) {
                    errorView.setVisibility(View.GONE);
                    web.reload();
                    Toast.makeText(MainActivity.this, "새로고침", Toast.LENGTH_SHORT).show();
                }
                return true;
            }
        });
        root.addView(gear, gearLp);

        setupView = buildSetupView();
        root.addView(setupView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setupView.setVisibility(View.GONE);

        errorView = buildErrorView();
        root.addView(errorView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        errorView.setVisibility(View.GONE);

        setContentView(root);
    }

    private LinearLayout buildSetupView() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setBackgroundColor(BG);
        box.setGravity(Gravity.CENTER_VERTICAL);
        int pad = dp(24);
        box.setPadding(pad, dp(48), pad, pad);

        TextView title = new TextView(this);
        title.setText("치지직 리모컨");
        title.setTextColor(INK);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 26);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        box.addView(title);

        TextView desc = new TextView(this);
        desc.setText("웹 서버 주소를 입력해 주세요.\n"
                + "예: https://chzzk-live-deck.onrender.com\n\n"
                + "· 주소는 이 기기에 저장되고, 화면은 서버에서 그때그때 받아 옵니다.\n"
                + "· 서버가 업데이트되면 앱을 다시 설치하지 않아도 최신 화면이 보입니다.\n"
                + "· 오른쪽 위 ⚙ 를 누르면 언제든 주소를 바꿀 수 있습니다.");
        desc.setTextColor(DIM);
        desc.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        desc.setLineSpacing(dp(4), 1f);
        LinearLayout.LayoutParams descLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        descLp.topMargin = dp(14);
        box.addView(desc, descLp);

        urlInput = new EditText(this);
        urlInput.setHint("https://...");
        urlInput.setHintTextColor(0xFF5C697C);
        urlInput.setTextColor(INK);
        urlInput.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        urlInput.setSingleLine(true);
        urlInput.setImeOptions(EditorInfo.IME_ACTION_GO);
        urlInput.setInputType(android.text.InputType.TYPE_CLASS_TEXT
                | android.text.InputType.TYPE_TEXT_VARIATION_URI);
        urlInput.setBackgroundColor(0xFF161B29);
        urlInput.setPadding(dp(14), dp(12), dp(14), dp(12));
        LinearLayout.LayoutParams inputLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        inputLp.topMargin = dp(20);
        box.addView(urlInput, inputLp);

        Button save = new Button(this);
        save.setText("저장하고 열기");
        save.setAllCaps(false);
        save.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        save.setTextColor(Color.WHITE);
        save.setBackgroundColor(ACCENT);
        LinearLayout.LayoutParams saveLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(52));
        saveLp.topMargin = dp(14);
        save.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                saveUrlFromInput();
            }
        });
        box.addView(save, saveLp);

        Button retrySaved = new Button(this);
        retrySaved.setText("저장된 주소로 열기");
        retrySaved.setAllCaps(false);
        retrySaved.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        retrySaved.setTextColor(INK);
        retrySaved.setBackgroundColor(0xFF161B29);
        LinearLayout.LayoutParams retryLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(46));
        retryLp.topMargin = dp(8);
        retrySaved.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                if (serverUrl.length() > 0) {
                    setupView.setVisibility(View.GONE);
                    loadDeck();
                } else {
                    Toast.makeText(MainActivity.this,
                            "아직 저장된 주소가 없어요", Toast.LENGTH_SHORT).show();
                }
            }
        });
        box.addView(retrySaved, retryLp);

        return box;
    }

    private LinearLayout buildErrorView() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setBackgroundColor(BG);
        box.setGravity(Gravity.CENTER);
        int pad = dp(24);
        box.setPadding(pad, pad, pad, pad);

        errorTitle = new TextView(this);
        errorTitle.setText("서버에 연결하지 못했어요");
        errorTitle.setTextColor(INK);
        errorTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        errorTitle.setTypeface(Typeface.DEFAULT_BOLD);
        errorTitle.setGravity(Gravity.CENTER);
        box.addView(errorTitle);

        errorDetail = new TextView(this);
        errorDetail.setTextColor(DIM);
        errorDetail.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        errorDetail.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams dLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        dLp.topMargin = dp(12);
        box.addView(errorDetail, dLp);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams rowLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        rowLp.topMargin = dp(22);

        Button retry = new Button(this);
        retry.setText("다시 시도");
        retry.setAllCaps(false);
        retry.setTextColor(Color.WHITE);
        retry.setBackgroundColor(ACCENT);
        LinearLayout.LayoutParams rLp = new LinearLayout.LayoutParams(0, dp(48), 1f);
        retry.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                loadFailures = 0;
                cancelRetry();
                errorView.setVisibility(View.GONE);
                web.reload();
            }
        });
        row.addView(retry, rLp);

        Button change = new Button(this);
        change.setText("주소 변경");
        change.setAllCaps(false);
        change.setTextColor(INK);
        change.setBackgroundColor(0xFF161B29);
        LinearLayout.LayoutParams cLp = new LinearLayout.LayoutParams(0, dp(48), 1f);
        cLp.leftMargin = dp(8);
        change.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                showSetup();
            }
        });
        row.addView(change, cLp);

        box.addView(row, rowLp);
        return box;
    }

    // ------------------------------------------------------------------ WebView

    @SuppressWarnings("SetJavaScriptEnabled")
    private void configureWeb() {
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setJavaScriptCanOpenWindowsAutomatically(false);
        s.setSupportMultipleWindows(false);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setUserAgentString(s.getUserAgentString() + " ChzzkDeckApp/1.0");

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true);

        web.setBackgroundColor(BG);
        web.setOverScrollMode(View.OVER_SCROLL_NEVER);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if (request == null || request.getUrl() == null) return false;
                return openUrl(request.getUrl());
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                bar.setVisibility(View.GONE);
                errorView.setVisibility(View.GONE);
                loadFailures = 0;      // 화면이 떴으니 다음 실패는 처음부터 센다
                retrying = false;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request,
                                        WebResourceError error) {
                if (request != null && request.isForMainFrame()) {
                    autoRetry(error == null ? "연결 오류" : String.valueOf(error.getDescription()));
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request,
                                           android.webkit.WebResourceResponse response) {
                // Render가 잠에서 깨는 동안에는 502/503 HTML 안내 페이지가 온다.
                if (request != null && request.isForMainFrame()
                        && response != null && response.getStatusCode() >= 500) {
                    autoRetry("서버 준비 중 (HTTP " + response.getStatusCode() + ")");
                }
            }
        });

        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int newProgress) {
                if (newProgress < 100) {
                    bar.setVisibility(View.VISIBLE);
                    bar.setProgress(newProgress);
                } else {
                    bar.setVisibility(View.GONE);
                }
            }
        });
    }

    /** 화면 안 링크는 WebView에서, 바깥 사이트(치지직 등)는 기본 브라우저에서 연다. */
    private boolean openUrl(Uri uri) {
        String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase();
        if (!scheme.equals("http") && !scheme.equals("https")) {
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, uri));
            } catch (Exception ignored) {
            }
            return true;
        }
        String host = uri.getHost() == null ? "" : uri.getHost();
        String serverHost = Uri.parse(serverUrl).getHost();
        if (serverHost != null && serverHost.equalsIgnoreCase(host)) {
            return false;   // 같은 서버 → 앱 안에서
        }
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (Exception e) {
            return false;
        }
        return true;
    }

    // ------------------------------------------------------------------ 동작

    private void loadDeck() {
        if (serverUrl.length() == 0) {
            showSetup();
            return;
        }
        loadFailures = 0;
        cancelRetry();
        errorView.setVisibility(View.GONE);
        setupView.setVisibility(View.GONE);
        bar.setVisibility(View.VISIBLE);
        web.loadUrl(serverUrl + "/");
    }

    private void showSetup() {
        urlInput.setText(serverUrl);
        errorView.setVisibility(View.GONE);
        setupView.setVisibility(View.VISIBLE);
        urlInput.requestFocus();
    }

    private void saveUrlFromInput() {
        String normalized = normalize(urlInput.getText().toString());
        if (normalized == null) {
            Toast.makeText(this, "http:// 또는 https:// 로 시작하는 주소를 넣어 주세요",
                    Toast.LENGTH_LONG).show();
            return;
        }
        serverUrl = normalized;
        prefs.edit().putString(KEY_URL, normalized).apply();
        loadDeck();
    }

    /** "example.com" → "https://example.com" 처럼 다듬고, 쓸 수 없는 주소면 null. */
    private String normalize(String raw) {
        String v = raw == null ? "" : raw.trim();
        if (v.length() == 0) return null;
        if (!v.toLowerCase().startsWith("http://") && !v.toLowerCase().startsWith("https://")) {
            v = "https://" + v;
        }
        Uri uri;
        try {
            uri = Uri.parse(v);
        } catch (Exception e) {
            return null;
        }
        String host = uri.getHost();
        if (host == null || host.length() == 0 || host.indexOf('.') < 0 && !host.equals("localhost")) {
            return null;
        }
        while (v.endsWith("/")) {
            v = v.substring(0, v.length() - 1);
        }
        return v;
    }

    private void showError(String detail) {
        bar.setVisibility(View.GONE);
        errorTitle.setText("서버에 연결하지 못했어요");
        errorDetail.setText((detail == null || detail.length() == 0 ? "연결 오류" : detail)
                + "\n\n" + serverUrl);
        errorView.setVisibility(View.VISIBLE);
    }

    /** 첫 화면 로드가 실패하면 곧바로 오류 화면을 띄우지 않고 몇 번 스스로 다시 시도한다. */
    private void autoRetry(String reason) {
        if (retrying) return;
        if (loadFailures >= MAX_AUTO_RETRY) {
            showError(reason);
            return;
        }
        loadFailures++;
        cancelRetry();          // 이전에 잡아 둔 재시도가 있으면 지운다
        retrying = true;
        bar.setVisibility(View.GONE);
        errorTitle.setText("서버를 깨우는 중이에요");
        errorDetail.setText(reason + "\n" + loadFailures + "번째 자동 재시도 (최대 "
                + MAX_AUTO_RETRY + "회)\n잠시 기다리면 자동으로 다시 연결합니다.\n\n" + serverUrl);
        errorView.setVisibility(View.VISIBLE);
        retryRunnable = new Runnable() {
            @Override
            public void run() {
                retrying = false;
                errorView.setVisibility(View.GONE);
                bar.setVisibility(View.VISIBLE);
                if (serverUrl.length() > 0) web.loadUrl(serverUrl + "/");
            }
        };
        retryHandler.postDelayed(retryRunnable, AUTO_RETRY_DELAY_MS);
    }

    private void cancelRetry() {
        if (retryRunnable != null) {
            retryHandler.removeCallbacks(retryRunnable);
            retryRunnable = null;
        }
        retrying = false;
    }

    @Override
    public void onBackPressed() {
        if (setupView.getVisibility() == View.VISIBLE) {
            if (serverUrl.length() > 0) {
                setupView.setVisibility(View.GONE);
                return;
            }
        }
        if (errorView.getVisibility() == View.VISIBLE && serverUrl.length() > 0) {
            errorView.setVisibility(View.GONE);
            web.reload();
            return;
        }
        if (web.canGoBack()) {
            web.goBack();
            return;
        }
        super.onBackPressed();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web != null) web.onResume();
    }

    @Override
    protected void onPause() {
        if (web != null) web.onPause();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        cancelRetry();
        if (web != null) {
            root.removeView(web);
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }
}
