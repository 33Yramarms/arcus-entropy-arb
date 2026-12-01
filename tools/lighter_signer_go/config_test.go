package main

import "testing"

func TestValidateListenAcceptsLoopbackAndUnix(t *testing.T) {
	for _, ok := range []string{"127.0.0.1:18080", "127.0.0.1:1", "unix:///tmp/lighter-signer.sock", "/tmp/lighter-signer.sock"} {
		if err := validateListen(ok); err != nil {
			t.Fatalf("validateListen(%q) = %v", ok, err)
		}
	}
}

func TestValidateListenRejectsNonLoopback(t *testing.T) {
	for _, bad := range []string{"0.0.0.0:18080", "127.0.0.2:18080", "localhost:18080", "[::1]:18080", "example.com:80", "unix://relative.sock", "127.0.0.1", ":18080"} {
		if err := validateListen(bad); err == nil {
			t.Fatalf("validateListen(%q) unexpectedly succeeded", bad)
		}
	}
}

func TestValidateChainIDLockedTo300(t *testing.T) {
	if err := validateChainID(LockedChainID); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []uint32{304, 466324, 1, 0, 301} {
		if err := validateChainID(bad); err == nil {
			t.Fatalf("chain %d should be refused", bad)
		}
	}
}

func TestLoadConfigRefusesMainnetChainAndReservedIndex(t *testing.T) {
	base := map[string]string{
		"LIGHTER_SIGNER_API_SK":        "00", // format checked later by NewTxClient; loadConfig only requires non-empty
		"LIGHTER_SIGNER_DMS_SK":        "01",
		"LIGHTER_SIGNER_ACCOUNT_INDEX": "1",
		"LIGHTER_SIGNER_API_KEY_INDEX": "4",
		"LIGHTER_SIGNER_DMS_KEY_INDEX": "5",
		"LIGHTER_SIGNER_LISTEN":        "127.0.0.1:18080",
	}
	cfg, err := loadConfig(base)
	if err != nil {
		t.Fatalf("valid cfg: %v", err)
	}
	if cfg.TradeIndex != 4 || cfg.DMSIndex != 5 || cfg.SingleKeyMode {
		t.Fatalf("slots: trade=%d dms=%d single=%v", cfg.TradeIndex, cfg.DMSIndex, cfg.SingleKeyMode)
	}
	for _, chain := range []string{"304", "466324", "1"} {
		env := clone(base)
		env["LIGHTER_SIGNER_CHAIN_ID"] = chain
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("chain %s should be refused", chain)
		}
	}
	for _, idx := range []string{"0", "3", "157", "255"} {
		env := clone(base)
		env["LIGHTER_SIGNER_API_KEY_INDEX"] = idx
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("trade index %s should be refused", idx)
		}
		env = clone(base)
		env["LIGHTER_SIGNER_DMS_KEY_INDEX"] = idx
		if _, err := loadConfig(env); err == nil {
			t.Fatalf("DMS index %s should be refused", idx)
		}
	}
	same := clone(base)
	same["LIGHTER_SIGNER_DMS_KEY_INDEX"] = "4" // different key material, same index
	if _, err := loadConfig(same); err == nil {
		t.Fatal("same index with different key material should be refused")
	}
	missing := clone(base)
	delete(missing, "LIGHTER_SIGNER_DMS_SK") // index 5 remains, no material
	if _, err := loadConfig(missing); err == nil {
		t.Fatal("DMS index without DMS key should be refused")
	}
	env := clone(base)
	env["LIGHTER_SIGNER_LISTEN"] = "0.0.0.0:18080"
	if _, err := loadConfig(env); err == nil {
		t.Fatal("0.0.0.0 listen should be refused")
	}
}

func TestAllowedAPIKeyIndex(t *testing.T) {
	for _, ok := range []uint8{4, 156, 158, 254} {
		if !allowedAPIKeyIndex(ok) {
			t.Fatalf("%d should be allowed", ok)
		}
	}
	for _, bad := range []uint8{0, 1, 2, 3, 157, 255} {
		if allowedAPIKeyIndex(bad) {
			t.Fatalf("%d should be reserved", bad)
		}
	}
}

func TestLoadConfigSingleKeyMode(t *testing.T) {
	base := map[string]string{
		"LIGHTER_SIGNER_API_SK":        "00",
		"LIGHTER_SIGNER_ACCOUNT_INDEX": "1",
		"LIGHTER_SIGNER_API_KEY_INDEX": "4",
		"LIGHTER_SIGNER_LISTEN":        "127.0.0.1:18080",
	}
	cfg, err := loadConfig(base)
	if err != nil {
		t.Fatalf("omit DMS: %v", err)
	}
	if !cfg.SingleKeyMode || cfg.TradeIndex != 4 || cfg.DMSIndex != 4 {
		t.Fatalf("omit DMS: single=%v trade=%d dms=%d", cfg.SingleKeyMode, cfg.TradeIndex, cfg.DMSIndex)
	}

	sameIdx := clone(base)
	sameIdx["LIGHTER_SIGNER_DMS_KEY_INDEX"] = "4"
	cfg, err = loadConfig(sameIdx)
	if err != nil {
		t.Fatalf("index==trade without SK: %v", err)
	}
	if !cfg.SingleKeyMode || cfg.DMSIndex != 4 {
		t.Fatalf("index==trade without SK: %+v", cfg)
	}

	sameKey := clone(base)
	sameKey["LIGHTER_SIGNER_DMS_SK"] = "00"
	sameKey["LIGHTER_SIGNER_DMS_KEY_INDEX"] = "4"
	cfg, err = loadConfig(sameKey)
	if err != nil {
		t.Fatalf("same SK+index: %v", err)
	}
	if !cfg.SingleKeyMode {
		t.Fatal("same SK+index should be single-key")
	}

	// 0x prefix / case should still compare as the same material
	prefixed := clone(base)
	prefixed["LIGHTER_SIGNER_API_SK"] = "0xAb"
	prefixed["LIGHTER_SIGNER_DMS_SK"] = "AB"
	prefixed["LIGHTER_SIGNER_DMS_KEY_INDEX"] = "4"
	cfg, err = loadConfig(prefixed)
	if err != nil || !cfg.SingleKeyMode {
		t.Fatalf("normalized same material: cfg=%+v err=%v", cfg, err)
	}

	skNoIdx := clone(base)
	skNoIdx["LIGHTER_SIGNER_DMS_SK"] = "01"
	if _, err := loadConfig(skNoIdx); err == nil {
		t.Fatal("DMS SK without index should be refused")
	}
}

func clone(m map[string]string) map[string]string {
	out := make(map[string]string, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}
