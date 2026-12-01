// Command lighter-signer is a loopback-only signing bridge over official elliottech/lighter-go.
//
// It never listens on a non-loopback address, never uses mainnet chain ids 304 or 466324,
// reads API-key material only from the environment, and does not log secrets.
package main

import (
	"fmt"
	"os"
)

func main() {
	if err := run(envMap(os.Environ())); err != nil {
		fmt.Fprintln(os.Stderr, err.Error())
		os.Exit(1)
	}
}
