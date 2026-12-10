# digest-board

Standalone Nix app flake for the daily action digest board (draft-only Gmail + read-only WhatsApp), following the `tfwe/pi-nixos` App-Flake Contract (ADR D-54).

## Flake Outputs

- `packages.{aarch64-linux,x86_64-linux}.default`
- `checks.{aarch64-linux,x86_64-linux}.default`
- `devShells.{aarch64-linux,x86_64-linux}.default`
- `nixosModules.default` (`services.digest-board`)

## Local Verification

```bash
nix flake check
```
