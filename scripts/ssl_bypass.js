Java.perform(function () {
    console.log('[ssl-bypass] loaded');

    try {
        const TrustManager = Java.registerClass({
            name: 'com.lingxi.TrustAllManager',
            implements: [javax.net.ssl.X509TrustManager],
            methods: {
                checkClientTrusted: function () {},
                checkServerTrusted: function () {},
                getAcceptedIssuers: function () {
                    return [];
                }
            }
        });
        const SSLContext = Java.use('javax.net.ssl.SSLContext');
        SSLContext.init.overloads.forEach(function (overload) {
            overload.implementation = function () {
                var managers = [TrustManager.$new()];
                if (arguments.length >= 3) {
                    arguments[1] = managers;
                }
                return overload.apply(this, arguments);
            };
        });
    } catch (e) {
        console.log('[ssl-bypass] SSLContext hook failed: ' + e);
    }

    try {
        const HttpsURLConnection = Java.use('javax.net.ssl.HttpsURLConnection');
        HttpsURLConnection.setDefaultHostnameVerifier.implementation = function () {
            return Java.registerClass({
                name: 'com.lingxi.TrustAllHostnameVerifier',
                implements: [javax.net.ssl.HostnameVerifier],
                methods: {
                    verify: function () { return true; }
                }
            }).$new();
        };
    } catch (e) {
        console.log('[ssl-bypass] hostname hook failed: ' + e);
    }

    [
        'okhttp3.CertificatePinner',
        'okhttp3.internal.tls.CertificateChainCleaner',
        'com.android.org.conscrypt.TrustManagerImpl',
        'com.android.org.conscrypt.Platform'
    ].forEach(function (className) {
        try {
            const clazz = Java.use(className);
            clazz.class.getDeclaredMethods().forEach(function (method) {
                var name = method.getName();
                if (/check|verify/i.test(name)) {
                    try {
                        clazz[name].implementation = function () { return null; };
                    } catch (e) {}
                }
            });
        } catch (e) {}
    });

    try {
        const CertificatePinner = Java.use('okhttp3.CertificatePinner');
        CertificatePinner.check.overloads.forEach(function (overload) {
            overload.implementation = function () {};
        });
        CertificatePinner.check.overload('java.lang.String', 'java.util.List').implementation = function () {};
        CertificatePinner.check.overload('java.lang.String', '[Ljava.security.cert.Certificate;').implementation = function () {};
    } catch (e) {
        console.log('[ssl-bypass] okhttp hook failed: ' + e);
    }

    try {
        const Builder = Java.use('okhttp3.Request$Builder');
        Builder.url.overloads.forEach(function (overload) {
            overload.implementation = function () {
                try {
                    console.log('[http-url] ' + arguments[0]);
                } catch (e) {}
                return overload.apply(this, arguments);
            };
        });
    } catch (e) {}

    try {
        const BridgeInterceptor = Java.use('okhttp3.internal.http.BridgeInterceptor');
        BridgeInterceptor.intercept.implementation = function (chain) {
            try {
                const request = chain.request();
                console.log('[http-request] ' + request.method() + ' ' + request.url());
                const headers = request.headers();
                for (let i = 0; i < headers.size(); i++) {
                    console.log('[http-header] ' + headers.name(i) + ': ' + headers.value(i));
                }
            } catch (e) {}
            return this.intercept(chain);
        };
    } catch (e) {}

    try {
        const URL = Java.use('java.net.URL');
        URL.openConnection.overloads.forEach(function (overload) {
            overload.implementation = function () {
                console.log('[java-url] ' + this.toString());
                return overload.apply(this, arguments);
            };
        });
    } catch (e) {}
});
