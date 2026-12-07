package main

import (
	"encoding/json"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// All key material here is generated in-test by the official GenerateAPIKey (testKeyHex); never real keys.

func mainnetEnv(t *testing.T) map[string]string {
	t.Helper()
	return map[string]string{
		"LIGHTER_SIGNER_ENV":              "mainnet",
		"LIGHTER_MAINNET_TRADE_SK":        testKeyHex(t),
		"LIGHTER_MAINNET_TRADE_KEY_INDEX": "4",
		"LIGHTER_MAINNET_DMS_SK":          testKeyHex(t),
		"LIGHTER_MAINNET_DMS_KEY_INDEX":   "5",
		"LIGHTER_SIGNER_ACCOUNT_INDEX":    "1",
		"LIGHTER_SIGNER_LISTEN":           "127.0.0.1:18080",
	}
}

func testnetEnv() map[string]string {
	return map[string]string{
		"LIGHTER_SIGNER_API_SK":        "00",
		"LIGHTER_SIGNER_ACCOUNT_INDEX": "1",
		"LIGHTER_SIGNER_API_KEY_INDEX": "4",
	}
}

func TestSignerEnvDefaultsToTestnetAndIsExact(t *testing.T) {
	cfg, err := loadConfig(testnetEnv())
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Env != EnvTestnet || cfg.ChainID != LockedChainID || !cfg.SingleKeyMode {
		t.Fatalf("default env: %+v", cfg.Env)
	}
	env := clone(testnetEnv())
	env["LIGHTER_SIGNER_ENV"] = "testnet"
	if cfg, err := loadConfig(env); err != nil || cfg.Env != EnvTestnet {
		t.Fatalf("explicit testnet: %v", err)
	}
	for _, bad := range []string{"Mainnet", "MAINNET", "mainnet ", " testnet", "prod", "rh", "devnet"} {
		env := clone(testnetEnv())
		env["LIGHTER_SIGNER_ENV"] = bad
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("LIGHTER_SIGNER_ENV=%q should be refused", bad)
		}
	}
}

func TestTestnetChainLock(t *testing.T) {
	for _, bad := range []uint32{304, 466324, 1, 0} {
		if err := validateChainIDForEnv(EnvTestnet, bad); err == nil {
			t.Fatalf("testnet should refuse %d", bad)
		}
	}
	if err := validateChainIDForEnv(EnvTestnet, 300); err != nil {
		t.Fatal(err)
	}
}

func TestMainnetChainLock(t *testing.T) {
	for _, bad := range []uint32{300, 466324, 1, 0, 305} {
		if err := validateChainIDForEnv(EnvMainnet, bad); err == nil {
			t.Fatalf("mainnet should refuse %d", bad)
		}
	}
	if err := validateChainIDForEnv(EnvMainnet, 304); err != nil {
		t.Fatal(err)
	}
	for _, chain := range []string{"300", "466324", "1"} {
		env := mainnetEnv(t)
		env["LIGHTER_SIGNER_CHAIN_ID"] = chain
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("mainnet chain %s should be refused", chain)
		}
	}
	env := mainnetEnv(t)
	env["LIGHTER_SIGNER_CHAIN_ID"] = "304"
	if _, err := loadConfig(env); err != nil {
		t.Fatal(err)
	}
}

func TestMainnetLoadsDualKey(t *testing.T) {
	cfg, err := loadConfig(mainnetEnv(t))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Env != EnvMainnet || cfg.ChainID != MainnetChainID || cfg.SingleKeyMode || cfg.TradeIndex != 4 || cfg.DMSIndex != 5 {
		t.Fatalf("mainnet cfg: env=%s chain=%d single=%v trade=%d dms=%d", cfg.Env, cfg.ChainID, cfg.SingleKeyMode, cfg.TradeIndex, cfg.DMSIndex)
	}
}

func TestMainnetRefusesSingleKeyAndBadIndexes(t *testing.T) {
	cases := map[string]func(map[string]string){
		"no dms sk":        func(e map[string]string) { delete(e, "LIGHTER_MAINNET_DMS_SK") },
		"no trade sk":      func(e map[string]string) { delete(e, "LIGHTER_MAINNET_TRADE_SK") },
		"no dms index":     func(e map[string]string) { delete(e, "LIGHTER_MAINNET_DMS_KEY_INDEX") },
		"no trade index":   func(e map[string]string) { delete(e, "LIGHTER_MAINNET_TRADE_KEY_INDEX") },
		"equal index":      func(e map[string]string) { e["LIGHTER_MAINNET_DMS_KEY_INDEX"] = "4" },
		"same material":    func(e map[string]string) { e["LIGHTER_MAINNET_DMS_SK"] = e["LIGHTER_MAINNET_TRADE_SK"] },
		"no account":       func(e map[string]string) { delete(e, "LIGHTER_SIGNER_ACCOUNT_INDEX") },
		"trade idx 3":      func(e map[string]string) { e["LIGHTER_MAINNET_TRADE_KEY_INDEX"] = "3" },
		"trade idx 157":    func(e map[string]string) { e["LIGHTER_MAINNET_TRADE_KEY_INDEX"] = "157" },
		"dms idx 255":      func(e map[string]string) { e["LIGHTER_MAINNET_DMS_KEY_INDEX"] = "255" },
		"dms idx 0":        func(e map[string]string) { e["LIGHTER_MAINNET_DMS_KEY_INDEX"] = "0" },
		"testnet sk mixed": func(e map[string]string) { e["LIGHTER_TESTNET_API_SK"] = "00" },
		"signer sk mixed":  func(e map[string]string) { e["LIGHTER_SIGNER_API_SK"] = "00" },
		"non-loopback":     func(e map[string]string) { e["LIGHTER_SIGNER_LISTEN"] = "0.0.0.0:1" },
	}
	for name, mut := range cases {
		env := mainnetEnv(t)
		mut(env)
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("%s: mainnet config should be refused", name)
		}
	}
	for _, ok := range []string{"156", "158", "254"} {
		env := mainnetEnv(t)
		env["LIGHTER_MAINNET_TRADE_KEY_INDEX"] = ok
		if _, err := loadConfig(env); err != nil {
			t.Fatalf("index %s should be allowed: %v", ok, err)
		}
	}
}

func TestTestnetRefusesMainnetKeyVars(t *testing.T) {
	for _, k := range mainnetKeyVars {
		env := clone(testnetEnv())
		env[k] = "5"
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("testnet with %s set should be refused", k)
		}
	}
}

func TestNewServiceMainnetRefusesSingleKeyStruct(t *testing.T) {
	key := testKeyHex(t)
	cfg := config{Listen: "127.0.0.1:0", ChainID: MainnetChainID, Env: EnvMainnet, TradeKeyHex: key, DMSKeyHex: key,
		TradeIndex: 4, DMSIndex: 4, AccountIndex: 1, SingleKeyMode: true}
	if _, err := newService(cfg, log.New(io.Discard, "", 0)); err == nil {
		t.Fatal("mainnet single-key service must be refused")
	}
	cfg = config{Listen: "127.0.0.1:0", ChainID: LockedChainID, Env: EnvMainnet, TradeKeyHex: testKeyHex(t), DMSKeyHex: testKeyHex(t),
		TradeIndex: 4, DMSIndex: 5, AccountIndex: 1}
	if _, err := newService(cfg, log.New(io.Discard, "", 0)); err == nil {
		t.Fatal("mainnet env with chain 300 must be refused")
	}
	cfg = config{Listen: "127.0.0.1:0", ChainID: MainnetChainID, TradeKeyHex: testKeyHex(t), DMSKeyHex: testKeyHex(t),
		TradeIndex: 4, DMSIndex: 5, AccountIndex: 1}
	if _, err := newService(cfg, log.New(io.Discard, "", 0)); err == nil {
		t.Fatal("testnet (default) env with chain 304 must be refused")
	}
}

func healthOf(t *testing.T, svc *signerService) map[string]any {
	t.Helper()
	rr := httptest.NewRecorder()
	svc.routes().ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/health", nil))
	if rr.Code != http.StatusOK {
		t.Fatalf("health %d", rr.Code)
	}
	var out map[string]any
	if err := json.Unmarshal(rr.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func TestHealthReportsEnv(t *testing.T) {
	h := healthOf(t, testService(t))
	if h["env"] != "testnet" || h["chainId"].(float64) != 300 {
		t.Fatalf("testnet health: %v", h)
	}
	cfg, err := loadConfig(mainnetEnv(t))
	if err != nil {
		t.Fatal(err)
	}
	svc, err := newService(cfg, log.New(io.Discard, "", 0))
	if err != nil {
		t.Fatalf("mainnet newService: %v", err)
	}
	h = healthOf(t, svc)
	if h["env"] != "mainnet" || h["chainId"].(float64) != 304 || h["singleKeyMode"] != false ||
		h["tradeKeyIndex"].(float64) != 4 || h["dmsKeyIndex"].(float64) != 5 {
		t.Fatalf("mainnet health: %v", h)
	}
	body, _ := json.Marshal(h)
	for _, secret := range []string{cfg.TradeKeyHex, cfg.DMSKeyHex} {
		if strings.Contains(string(body), normalizeKeyHex(secret)) {
			t.Fatal("health leaked key material")
		}
	}
}
