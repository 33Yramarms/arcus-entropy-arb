package main

import (
	"bytes"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/elliottech/lighter-go/client"
)

// A throwaway key generated at test time via official GenerateAPIKey. Not an exchange secret.
func testKeyHex(t *testing.T) string {
	t.Helper()
	priv, _, err := client.GenerateAPIKey()
	if err != nil {
		t.Fatalf("GenerateAPIKey: %v", err)
	}
	if priv == "" {
		t.Fatal("GenerateAPIKey returned an empty key")
	}
	return priv
}

func testService(t *testing.T) *signerService {
	t.Helper()
	cfg := config{
		Listen:        "127.0.0.1:0",
		ChainID:       LockedChainID,
		TradeKeyHex:   testKeyHex(t),
		TradeIndex:    4,
		DMSKeyHex:     testKeyHex(t),
		DMSIndex:      5,
		AccountIndex:  1,
		SingleKeyMode: false,
	}
	svc, err := newService(cfg, log.New(io.Discard, "", 0))
	if err != nil {
		t.Fatalf("newService: %v", err)
	}
	return svc
}

func postJSON(t *testing.T, h http.Handler, path string, body any) *httptest.ResponseRecorder {
	t.Helper()
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader(raw))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestSignCreateCancelCancelAllAndAuthToken(t *testing.T) {
	svc := testService(t)
	h := svc.routes()
	nonce := int64(1)
	create := postJSON(t, h, "/v1/sign/create-order", map[string]any{
		"market_index": 4096, "client_order_index": 7, "base_amount": 100, "price": 604649,
		"is_ask": 1, "order_type": 0, "time_in_force": 0, "reduce_only": 0,
		"trigger_price": 0, "order_expiry": 0, "nonce": nonce,
		"api_key_index": 4, "account_index": 1, "chain_id": 300,
	})
	if create.Code != 200 {
		t.Fatalf("create: %d %s", create.Code, create.Body.String())
	}
	var created map[string]any
	if err := json.Unmarshal(create.Body.Bytes(), &created); err != nil {
		t.Fatal(err)
	}
	if created["txType"] != float64(14) { // TxTypeL2CreateOrder
		t.Fatalf("txType=%v want 14", created["txType"])
	}
	if _, ok := created["txInfo"].(string); !ok || created["txInfo"] == "" {
		t.Fatalf("missing txInfo: %v", created)
	}

	cancel := postJSON(t, h, "/v1/sign/cancel-order", map[string]any{
		"market_index": 4096, "order_index": 7, "nonce": int64(2),
		"api_key_index": 4, "account_index": 1,
	})
	if cancel.Code != 200 {
		t.Fatalf("cancel: %d %s", cancel.Code, cancel.Body.String())
	}
	var cancelled map[string]any
	_ = json.Unmarshal(cancel.Body.Bytes(), &cancelled)
	if cancelled["txType"] != float64(15) {
		t.Fatalf("cancel txType=%v want 15", cancelled["txType"])
	}

	all := postJSON(t, h, "/v1/sign/cancel-all", map[string]any{
		"time_in_force": 1, "time": time.Now().Add(6 * time.Minute).UnixMilli(),
		"cancel_all_market_index": 255, "nonce": int64(3),
		"api_key_index": 5, "account_index": 1,
	})
	if all.Code != 200 {
		t.Fatalf("cancel-all: %d %s", all.Code, all.Body.String())
	}
	var allBody map[string]any
	_ = json.Unmarshal(all.Body.Bytes(), &allBody)
	if allBody["txType"] != float64(16) {
		t.Fatalf("cancel-all txType=%v want 16", allBody["txType"])
	}

	auth := postJSON(t, h, "/v1/auth-token", map[string]any{
		"deadline_unix": time.Now().Add(time.Hour).Unix(),
		"api_key_index": 4, "account_index": 1,
	})
	if auth.Code != 200 {
		t.Fatalf("auth: %d %s", auth.Code, auth.Body.String())
	}
	var tok map[string]any
	_ = json.Unmarshal(auth.Body.Bytes(), &tok)
	s, _ := tok["authToken"].(string)
	if s == "" || !strings.Contains(s, ":") {
		t.Fatalf("bad auth token: %v", tok)
	}

	// auto-fetch nonce refused
	bad := postJSON(t, h, "/v1/sign/create-order", map[string]any{
		"market_index": 4096, "client_order_index": 1, "base_amount": 1, "price": 1,
		"nonce": int64(-1), "api_key_index": 4, "account_index": 1,
	})
	if bad.Code == 200 {
		t.Fatal("nonce -1 should be refused")
	}

	// mainnet chain refused
	main := postJSON(t, h, "/v1/sign/create-order", map[string]any{
		"market_index": 4096, "client_order_index": 1, "base_amount": 1, "price": 1,
		"nonce": int64(1), "chain_id": 304,
	})
	if main.Code == 200 || !strings.Contains(main.Body.String(), "MAINNET") && !strings.Contains(main.Body.String(), "304") {
		t.Fatalf("chain 304 should be refused: %s", main.Body.String())
	}

	// auth expiry > 8h refused
	long := postJSON(t, h, "/v1/auth-token", map[string]any{
		"deadline_unix": time.Now().Add(9 * time.Hour).Unix(),
		"api_key_index": 4, "account_index": 1,
	})
	if long.Code == 200 {
		t.Fatal("9h auth token should be refused")
	}
}

func TestHealthAndWrongIndex(t *testing.T) {
	svc := testService(t)
	req := httptest.NewRequest(http.MethodGet, "/health", nil)
	rec := httptest.NewRecorder()
	svc.routes().ServeHTTP(rec, req)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"chainId":300`) {
		t.Fatalf("health: %d %s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"tradeKeyIndex":4`) || !strings.Contains(rec.Body.String(), `"dmsKeyIndex":5`) {
		t.Fatalf("health should report both slots: %s", rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"singleKeyMode":false`) {
		t.Fatalf("dual health should report singleKeyMode=false: %s", rec.Body.String())
	}
	// index 6 is not a loaded slot
	mismatch := postJSON(t, svc.routes(), "/v1/auth-token", map[string]any{
		"deadline_unix": time.Now().Add(time.Hour).Unix(),
		"api_key_index": 6, "account_index": 1,
	})
	if mismatch.Code == 200 {
		t.Fatal("unloaded api_key_index should be refused")
	}
	// CreateAuthToken may use either loaded slot (default trade).
	dmsAuth := postJSON(t, svc.routes(), "/v1/auth-token", map[string]any{
		"deadline_unix": time.Now().Add(time.Hour).Unix(),
		"api_key_index": 5, "account_index": 1,
	})
	if dmsAuth.Code != 200 {
		t.Fatalf("auth on DMS slot should succeed: %d %s", dmsAuth.Code, dmsAuth.Body.String())
	}
}

func TestSlotRoutingRejectsCrossUse(t *testing.T) {
	svc := testService(t)
	h := svc.routes()
	// TxType 14/15 must not use the DMS slot
	create := postJSON(t, h, "/v1/sign/create-order", map[string]any{
		"market_index": 4096, "client_order_index": 1, "base_amount": 1, "price": 1,
		"is_ask": 0, "order_type": 0, "time_in_force": 0, "reduce_only": 0,
		"trigger_price": 0, "order_expiry": 0, "nonce": int64(1),
		"api_key_index": 5, "account_index": 1,
	})
	if create.Code == 200 || !strings.Contains(create.Body.String(), "trade key slot") {
		t.Fatalf("create on DMS slot should be refused: %d %s", create.Code, create.Body.String())
	}
	cancel := postJSON(t, h, "/v1/sign/cancel-order", map[string]any{
		"market_index": 4096, "order_index": 1, "nonce": int64(2),
		"api_key_index": 5, "account_index": 1,
	})
	if cancel.Code == 200 || !strings.Contains(cancel.Body.String(), "trade key slot") {
		t.Fatalf("cancel on DMS slot should be refused: %d %s", cancel.Code, cancel.Body.String())
	}
	// TxType 16 must not use the trade slot
	all := postJSON(t, h, "/v1/sign/cancel-all", map[string]any{
		"time_in_force": 1, "time": time.Now().Add(6 * time.Minute).UnixMilli(),
		"cancel_all_market_index": 255, "nonce": int64(3),
		"api_key_index": 4, "account_index": 1,
	})
	if all.Code == 200 || !strings.Contains(all.Body.String(), "DMS key slot") {
		t.Fatalf("cancel-all on trade slot should be refused: %d %s", all.Code, all.Body.String())
	}
}

func testServiceSingleKey(t *testing.T) *signerService {
	t.Helper()
	key := testKeyHex(t)
	cfg := config{
		Listen:        "127.0.0.1:0",
		ChainID:       LockedChainID,
		TradeKeyHex:   key,
		TradeIndex:    4,
		DMSKeyHex:     key,
		DMSIndex:      4,
		AccountIndex:  1,
		SingleKeyMode: true,
	}
	svc, err := newService(cfg, log.New(io.Discard, "", 0))
	if err != nil {
		t.Fatalf("newService single-key: %v", err)
	}
	if svc.trade != svc.dms {
		t.Fatal("single-key mode should alias the DMS client to the trade client")
	}
	return svc
}

func TestSingleKeyModeSignsAllKindsOnTradeIndex(t *testing.T) {
	svc := testServiceSingleKey(t)
	h := svc.routes()
	req := httptest.NewRequest(http.MethodGet, "/health", nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"singleKeyMode":true`) {
		t.Fatalf("health: %d %s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"tradeKeyIndex":4`) || !strings.Contains(rec.Body.String(), `"dmsKeyIndex":4`) {
		t.Fatalf("health indexes: %s", rec.Body.String())
	}

	create := postJSON(t, h, "/v1/sign/create-order", map[string]any{
		"market_index": 4096, "client_order_index": 7, "base_amount": 100, "price": 604649,
		"is_ask": 1, "order_type": 0, "time_in_force": 0, "reduce_only": 0,
		"trigger_price": 0, "order_expiry": 0, "nonce": int64(1),
		"api_key_index": 4, "account_index": 1, "chain_id": 300,
	})
	if create.Code != 200 {
		t.Fatalf("create: %d %s", create.Code, create.Body.String())
	}
	cancel := postJSON(t, h, "/v1/sign/cancel-order", map[string]any{
		"market_index": 4096, "order_index": 7, "nonce": int64(2),
		"api_key_index": 4, "account_index": 1,
	})
	if cancel.Code != 200 {
		t.Fatalf("cancel: %d %s", cancel.Code, cancel.Body.String())
	}
	all := postJSON(t, h, "/v1/sign/cancel-all", map[string]any{
		"time_in_force": 1, "time": time.Now().Add(6 * time.Minute).UnixMilli(),
		"cancel_all_market_index": 255, "nonce": int64(3),
		"api_key_index": 4, "account_index": 1,
	})
	if all.Code != 200 {
		t.Fatalf("cancel-all on trade index in single-key mode: %d %s", all.Code, all.Body.String())
	}
	auth := postJSON(t, h, "/v1/auth-token", map[string]any{
		"deadline_unix": time.Now().Add(time.Hour).Unix(),
		"api_key_index": 4, "account_index": 1,
	})
	if auth.Code != 200 {
		t.Fatalf("auth: %d %s", auth.Code, auth.Body.String())
	}
	bad := postJSON(t, h, "/v1/sign/cancel-all", map[string]any{
		"time_in_force": 1, "time": time.Now().Add(6 * time.Minute).UnixMilli(),
		"cancel_all_market_index": 255, "nonce": int64(4),
		"api_key_index": 5, "account_index": 1,
	})
	if bad.Code == 200 || !strings.Contains(bad.Body.String(), "not a loaded slot") {
		t.Fatalf("unloaded index in single-key mode should be refused: %d %s", bad.Code, bad.Body.String())
	}
}
