package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/elliottech/lighter-go/client"
	"github.com/elliottech/lighter-go/types"
)

const maxBody = 1 << 16

type signerService struct {
	cfg    config
	trade  *client.TxClient
	dms    *client.TxClient
	logger *log.Logger
}

func newService(cfg config, logger *log.Logger) (*signerService, error) {
	// apiClient is deliberately nil: this process must not fetch nonces from Lighter.
	cfg.Env = envOrDefault(cfg.Env)
	if err := validateChainIDForEnv(cfg.Env, cfg.ChainID); err != nil {
		return nil, err
	}
	if cfg.Env == EnvMainnet && (cfg.SingleKeyMode || cfg.TradeIndex == cfg.DMSIndex || sameKeyMaterial(cfg.TradeKeyHex, cfg.DMSKeyHex)) {
		return nil, fmt.Errorf("mainnet refuses single-key mode (separate trade and DMS keys and indexes required)")
	}
	locked := lockedChainFor(cfg.Env)
	trade, err := client.NewTxClient(nil, cfg.TradeKeyHex, cfg.AccountIndex, cfg.TradeIndex, cfg.ChainID)
	if err != nil {
		// Do not wrap the key into the error string.
		return nil, fmt.Errorf("failed to initialize official trade TxClient (check key material / indexes, value not logged)")
	}
	if trade.GetChainId() != locked {
		return nil, fmt.Errorf("TxClient chain id is not the locked %s id", cfg.Env)
	}
	if cfg.SingleKeyMode {
		return &signerService{cfg: cfg, trade: trade, dms: trade, logger: logger}, nil
	}
	dms, err := client.NewTxClient(nil, cfg.DMSKeyHex, cfg.AccountIndex, cfg.DMSIndex, cfg.ChainID)
	if err != nil {
		return nil, fmt.Errorf("failed to initialize official DMS TxClient (check key material / indexes, value not logged)")
	}
	if dms.GetChainId() != locked {
		return nil, fmt.Errorf("TxClient chain id is not the locked %s id", cfg.Env)
	}
	return &signerService{cfg: cfg, trade: trade, dms: dms, logger: logger}, nil
}

// clientFor routes a request to the trade or DMS slot.
//
// Create / cancel order (TxType 14/15) may only use the trade slot.
// Cancel-all (TxType 16) may only use the DMS slot.
// CreateAuthToken may use either loaded slot (the official token is bound to
// that API key index). When api_key_index is omitted, the trade slot is the
// default (private REST queries use the trade key).
func (s *signerService) clientFor(kind string, apiIdx *uint8) (*client.TxClient, error) {
	if s.cfg.SingleKeyMode {
		if apiIdx != nil && *apiIdx != s.cfg.TradeIndex {
			return nil, fmt.Errorf("api_key_index %d is not a loaded slot (single-key mode uses index %d)", *apiIdx, s.cfg.TradeIndex)
		}
		return s.trade, nil
	}
	switch kind {
	case "create", "cancel":
		if apiIdx != nil && *apiIdx != s.cfg.TradeIndex {
			return nil, fmt.Errorf("create/cancel order must use the trade key slot (index %d); got %d (DMS slot is %d; mixing them can trigger official error 71003)", s.cfg.TradeIndex, *apiIdx, s.cfg.DMSIndex)
		}
		return s.trade, nil
	case "cancel-all":
		if apiIdx != nil && *apiIdx != s.cfg.DMSIndex {
			return nil, fmt.Errorf("TxType 16 cancel-all must use the DMS key slot (index %d); got %d (trade slot is %d; a market-whitelisted trade key cannot cancel account-wide — official error 71003)", s.cfg.DMSIndex, *apiIdx, s.cfg.TradeIndex)
		}
		return s.dms, nil
	case "auth":
		if apiIdx == nil || *apiIdx == s.cfg.TradeIndex {
			return s.trade, nil
		}
		if *apiIdx == s.cfg.DMSIndex {
			return s.dms, nil
		}
		return nil, fmt.Errorf("api_key_index %d is not a loaded slot (trade %d, DMS %d)", *apiIdx, s.cfg.TradeIndex, s.cfg.DMSIndex)
	default:
		return nil, fmt.Errorf("unknown sign kind %q", kind)
	}
}

func (s *signerService) routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/health", s.handleHealth)
	mux.HandleFunc("/v1/sign/create-order", s.handleCreate)
	mux.HandleFunc("/v1/sign/cancel-order", s.handleCancel)
	mux.HandleFunc("/v1/sign/cancel-all", s.handleCancelAll)
	mux.HandleFunc("/v1/auth-token", s.handleAuth)
	return mux
}

func (s *signerService) handleHealth(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "env": envOrDefault(s.cfg.Env), "chainId": lockedChainFor(s.cfg.Env), "singleKeyMode": s.cfg.SingleKeyMode, "tradeKeyIndex": s.cfg.TradeIndex, "dmsKeyIndex": s.cfg.DMSIndex})
}

func (s *signerService) handleCreate(w http.ResponseWriter, r *http.Request) {
	var req struct {
		MarketIndex      int64   `json:"market_index"`
		ClientOrderIndex int64   `json:"client_order_index"`
		BaseAmount       int64   `json:"base_amount"`
		Price            uint32  `json:"price"`
		IsAsk            uint8   `json:"is_ask"`
		OrderType        uint8   `json:"order_type"`
		TimeInForce      uint8   `json:"time_in_force"`
		ReduceOnly       uint8   `json:"reduce_only"`
		TriggerPrice     uint32  `json:"trigger_price"`
		OrderExpiry      int64   `json:"order_expiry"`
		Nonce            *int64  `json:"nonce"`
		APIKeyIndex      *uint8  `json:"api_key_index"`
		AccountIndex     *int64  `json:"account_index"`
		ChainID          *uint32 `json:"chain_id"`
	}
	if err := decodeJSON(r, &req); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.authorize(req.ChainID, req.AccountIndex, req.Nonce); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	txc, err := s.clientFor("create", req.APIKeyIndex)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	tx, err := txc.GetCreateOrderTransaction(&types.CreateOrderTxReq{
		MarketIndex:      req.MarketIndex,
		ClientOrderIndex: req.ClientOrderIndex,
		BaseAmount:       req.BaseAmount,
		Price:            req.Price,
		IsAsk:            req.IsAsk,
		Type:             req.OrderType,
		TimeInForce:      req.TimeInForce,
		ReduceOnly:       req.ReduceOnly,
		TriggerPrice:     req.TriggerPrice,
		OrderExpiry:      req.OrderExpiry,
	}, &types.TransactOpts{Nonce: req.Nonce})
	if err != nil {
		writeErr(w, http.StatusBadRequest, "sign create-order failed: "+err.Error())
		s.logger.Printf("sign create-order failed: %s", err)
		return
	}
	info, err := tx.GetTxInfo()
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "encode txInfo failed")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"txType": tx.GetTxType(), "txInfo": info})
}

func (s *signerService) handleCancel(w http.ResponseWriter, r *http.Request) {
	var req struct {
		MarketIndex  int64   `json:"market_index"`
		OrderIndex   int64   `json:"order_index"`
		Nonce        *int64  `json:"nonce"`
		APIKeyIndex  *uint8  `json:"api_key_index"`
		AccountIndex *int64  `json:"account_index"`
		ChainID      *uint32 `json:"chain_id"`
	}
	if err := decodeJSON(r, &req); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.authorize(req.ChainID, req.AccountIndex, req.Nonce); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	txc, err := s.clientFor("cancel", req.APIKeyIndex)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	tx, err := txc.GetCancelOrderTransaction(&types.CancelOrderTxReq{
		MarketIndex: req.MarketIndex,
		Index:       req.OrderIndex,
	}, &types.TransactOpts{Nonce: req.Nonce})
	if err != nil {
		writeErr(w, http.StatusBadRequest, "sign cancel-order failed: "+err.Error())
		s.logger.Printf("sign cancel-order failed: %s", err)
		return
	}
	info, err := tx.GetTxInfo()
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "encode txInfo failed")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"txType": tx.GetTxType(), "txInfo": info})
}

func (s *signerService) handleCancelAll(w http.ResponseWriter, r *http.Request) {
	var req struct {
		TimeInForce          uint8   `json:"time_in_force"`
		Time                 int64   `json:"time"`
		CancelAllMarketIndex int64   `json:"cancel_all_market_index"`
		Nonce                *int64  `json:"nonce"`
		APIKeyIndex          *uint8  `json:"api_key_index"`
		AccountIndex         *int64  `json:"account_index"`
		ChainID              *uint32 `json:"chain_id"`
	}
	if err := decodeJSON(r, &req); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.authorize(req.ChainID, req.AccountIndex, req.Nonce); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	txc, err := s.clientFor("cancel-all", req.APIKeyIndex)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	ops := &types.TransactOpts{
		Nonce: req.Nonce,
		TxAttributes: &types.L2TxAttributes{
			CancelAllMarketIndex: &req.CancelAllMarketIndex,
		},
	}
	tx, err := txc.GetCancelAllOrdersTransaction(&types.CancelAllOrdersTxReq{
		TimeInForce: req.TimeInForce,
		Time:        req.Time,
	}, ops)
	if err != nil {
		writeErr(w, http.StatusBadRequest, "sign cancel-all failed: "+err.Error())
		s.logger.Printf("sign cancel-all failed: %s", err)
		return
	}
	info, err := tx.GetTxInfo()
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "encode txInfo failed")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"txType": tx.GetTxType(), "txInfo": info})
}

func (s *signerService) handleAuth(w http.ResponseWriter, r *http.Request) {
	var req struct {
		DeadlineUnix int64   `json:"deadline_unix"`
		APIKeyIndex  *uint8  `json:"api_key_index"`
		AccountIndex *int64  `json:"account_index"`
		ChainID      *uint32 `json:"chain_id"`
	}
	if err := decodeJSON(r, &req); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.authorize(req.ChainID, req.AccountIndex, nil); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	txc, err := s.clientFor("auth", req.APIKeyIndex)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	if req.DeadlineUnix <= 0 {
		writeErr(w, http.StatusBadRequest, "deadline_unix is required")
		return
	}
	now := time.Now().Unix()
	if req.DeadlineUnix-now > MaxAuthTTLSeconds {
		writeErr(w, http.StatusBadRequest, "auth token expiry exceeds official 8 hour maximum")
		return
	}
	if req.DeadlineUnix <= now {
		writeErr(w, http.StatusBadRequest, "deadline_unix is in the past")
		return
	}
	tok, err := txc.GetAuthToken(time.Unix(req.DeadlineUnix, 0))
	if err != nil {
		writeErr(w, http.StatusBadRequest, "CreateAuthToken failed: "+err.Error())
		s.logger.Printf("CreateAuthToken failed: %s", err)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"authToken": tok})
}

func (s *signerService) authorize(chain *uint32, acct *int64, nonce *int64) error {
	if chain != nil {
		if err := validateChainID(*chain); err != nil {
			return err
		}
	}
	if acct != nil && *acct != s.cfg.AccountIndex {
		return fmt.Errorf("account_index does not match the signer process")
	}
	if nonce != nil && *nonce == -1 {
		return fmt.Errorf("nonce -1 (auto-fetch) is refused; pass an explicit nonce (this process has no Lighter HTTP client)")
	}
	return nil
}

func decodeJSON(r *http.Request, dst any) error {
	if r.Method != http.MethodPost {
		return fmt.Errorf("POST required")
	}
	defer r.Body.Close()
	limited := io.LimitReader(r.Body, maxBody+1)
	raw, err := io.ReadAll(limited)
	if err != nil {
		return fmt.Errorf("read body failed")
	}
	if len(raw) > maxBody {
		return fmt.Errorf("body too large")
	}
	if err := json.Unmarshal(raw, dst); err != nil {
		return fmt.Errorf("invalid JSON")
	}
	return nil
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	raw, err := json.Marshal(body)
	if err != nil {
		http.Error(w, `{"error":"encode failed"}`, http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = w.Write(raw)
}

func writeErr(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]string{"error": msg})
}

func listen(listen string) (net.Listener, error) {
	if err := validateListen(listen); err != nil {
		return nil, err
	}
	if strings.HasPrefix(listen, "unix://") || strings.HasPrefix(listen, "/") {
		path := strings.TrimPrefix(listen, "unix://")
		_ = os.Remove(path)
		ln, err := net.Listen("unix", path)
		if err != nil {
			return nil, err
		}
		if err := os.Chmod(path, 0o600); err != nil {
			_ = ln.Close()
			return nil, err
		}
		return ln, nil
	}
	return net.Listen("tcp", listen)
}

func run(env map[string]string) error {
	logger := log.New(os.Stderr, "lighter-signer: ", log.LstdFlags)
	cfg, err := loadConfig(env)
	if err != nil {
		return err
	}
	svc, err := newService(cfg, logger)
	if err != nil {
		return err
	}
	ln, err := listen(cfg.Listen)
	if err != nil {
		return fmt.Errorf("listen failed: %w", err)
	}
	defer ln.Close()
	srv := &http.Server{Handler: svc.routes(), ReadHeaderTimeout: 5 * time.Second}
	if cfg.SingleKeyMode {
		logger.Printf("listening on %s (chain id %d, singleKeyMode=true, keyIndex=%d); the single key must not be market-whitelisted or official 71003 will reject TxType 16 cancel-all; keys are not logged", cfg.Listen, cfg.ChainID, cfg.TradeIndex)
	} else {
		logger.Printf("listening on %s (env %s, chain id %d, singleKeyMode=false, tradeKeyIndex=%d, dmsKeyIndex=%d); keys are not logged", cfg.Listen, envOrDefault(cfg.Env), cfg.ChainID, cfg.TradeIndex, cfg.DMSIndex)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	errCh := make(chan error, 1)
	go func() { errCh <- srv.Serve(ln) }()
	select {
	case <-ctx.Done():
		shut, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shut)
		return nil
	case err := <-errCh:
		if err == http.ErrServerClosed {
			return nil
		}
		return err
	}
}
