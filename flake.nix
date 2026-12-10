{
  description = "Standalone Nix app flake for digest-board (ADR D-54)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      systems = [ "aarch64-linux" "x86_64-linux" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;

      mkPackage = pkgs:
        pkgs.python3Packages.buildPythonApplication {
          pname = "digest-board";
          version = "0.1.0";
          pyproject = true;
          src = ./.;

          build-system = with pkgs.python3Packages; [ setuptools ];

          # Runtime Python deps inherited via sys.executable (find_py()) by
          # helper scripts invoked over subprocess (gmail_open_threads.py, etc.).
          propagatedBuildInputs = with pkgs.python3Packages; [
            pyyaml
            requests
            google-api-python-client
            google-auth
            google-auth-oauthlib
            google-auth-httplib2
          ];

          nativeCheckInputs = with pkgs.python3Packages; [ pytestCheckHook ];
          pythonImportsCheck = [ "digest_board.server" ];
        };
    in
    {
      packages = forAllSystems (system:
        let pkgs = nixpkgs.legacyPackages.${system};
        in { default = mkPackage pkgs; }
      );

      checks = forAllSystems (system:
        let pkgs = nixpkgs.legacyPackages.${system};
        in { default = mkPackage pkgs; }
      );

      devShells = forAllSystems (system:
        let pkgs = nixpkgs.legacyPackages.${system};
        in {
          default = pkgs.mkShell {
            packages = [
              (pkgs.python3.withPackages (ps: [
                ps.pytest
                ps.pyyaml
                ps.requests
                ps.google-api-python-client
                ps.google-auth
                ps.google-auth-oauthlib
                ps.google-auth-httplib2
              ]))
              pkgs.ruff
              pkgs.mypy
            ];
          };
        }
      );

      nixosModules.default = { config, lib, pkgs, ... }:
        let
          cfg = config.services.digest-board;
          defaultPkg = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
        in
        {
          options.services.digest-board = {
            enable = lib.mkEnableOption "Daily action digest board (draft-only Gmail + read-only WhatsApp)";

            package = lib.mkOption {
              type = lib.types.package;
              default = defaultPkg;
              description = "The digest-board package to run.";
            };

            user = lib.mkOption {
              type = lib.types.str;
              default = "comms";
              description = "Dedicated unprivileged system user for digest-board.";
            };

            group = lib.mkOption {
              type = lib.types.str;
              default = "comms";
              description = "Dedicated system group for digest-board.";
            };

            port = lib.mkOption {
              type = lib.types.port;
              default = 9130;
              description = "TCP listen port for digest-board.";
            };

            environmentFile = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "SOPS-rendered EnvironmentFile setting DIGEST_BOARD_HOST.";
            };

            stateDir = lib.mkOption {
              type = lib.types.str;
              default = "/var/lib/comms/digest-board";
              description = "Working directory for mutable digest-board state.";
            };

            hermesHome = lib.mkOption {
              type = lib.types.str;
              default = "/var/lib/hermes";
              description = "HERMES_HOME path for helper scripts and narrow state subpaths.";
            };

            whatsappSpike = lib.mkOption {
              type = lib.types.str;
              default = "/var/lib/comms/whatsapp-spike";
              description = "Path to read-only WhatsApp spike directory.";
            };

            readWritePaths = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [
                "/var/lib/comms/digest-board"
                "/var/lib/hermes/scripts"
                "/var/lib/hermes/state"
              ];
              description = "Narrow ReadWritePaths for digest-board (never broad /var/lib/hermes).";
            };
          };

          config = lib.mkIf cfg.enable {
            assertions = [
              {
                assertion = cfg.user != "carlo";
                message = "services.digest-board.user must be a dedicated system account, never carlo (ADR D-42).";
              }
              {
                assertion = !(builtins.elem "/var/lib/hermes" cfg.readWritePaths);
                message = "services.digest-board.readWritePaths must never include broad /var/lib/hermes (ADR D-45).";
              }
            ];

            systemd.tmpfiles.rules = [
              "d ${cfg.stateDir} 0750 ${cfg.user} ${cfg.group} -"
            ];

            systemd.services.digest-board = {
              description = "Daily action digest board (draft-only Gmail + read-only WhatsApp)";
              after = [ "network-online.target" "tailscaled.service" "supermemory.service" ];
              wants = [ "network-online.target" ];
              wantedBy = [ "multi-user.target" ];
              onFailure = [ "watchdog-alert@%n.service" ];
              serviceConfig = {
                Type = "simple";
                User = cfg.user;
                Group = cfg.group;
                WorkingDirectory = cfg.stateDir;
                EnvironmentFile = lib.optional (cfg.environmentFile != null) cfg.environmentFile;
                Environment = [
                  "DIGEST_BOARD_PORT=${toString cfg.port}"
                  "GMAIL_MODE=draft-only"
                  "WHATSAPP_READ_ONLY=1"
                  "WHATSAPP_SPIKE=${cfg.whatsappSpike}"
                  "HERMES_HOME=${cfg.hermesHome}"
                  "PATH=/run/current-system/sw/bin"
                ];
                ExecStart = "${cfg.package}/bin/digest-board";
                Restart = "on-failure";
                RestartSec = 15;
                StandardOutput = "journal";
                StandardError = "journal";
                ReadWritePaths = cfg.readWritePaths;

                # ADR D-42 / D-45 / D-49 / D-54 sandbox parity baseline (no hardware exemptions)
                ProtectSystem = "strict";
                ProtectHome = true;
                PrivateTmp = true;
                PrivateDevices = true;
                NoNewPrivileges = true;
                ProtectKernelTunables = true;
                ProtectKernelModules = true;
                ProtectControlGroups = true;
                ProtectKernelLogs = true;
                ProtectClock = true;
                ProtectHostname = true;
                LockPersonality = true;
                RestrictSUIDSGID = true;
                RestrictNamespaces = true;
                RestrictRealtime = true;
                SystemCallArchitectures = "native";
                CapabilityBoundingSet = "";
                AmbientCapabilities = "";
                UMask = "0027";
              };
            };
          };
        };
    };
}
