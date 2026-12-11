{
  description = "Uses Python and Vitis HLS to compile data-throughput frontends into RTL";

  inputs = {
    flake-utils.url = "github:numtide/flake-utils";
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
      ...
    }:
    let
      systems = [ "x86_64-linux" ];
    in
    flake-utils.lib.eachSystem systems (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
          overlays = [
            (final: prev: {
              p4c = prev.p4c.overrideAttrs (oldAttrs: rec {
                version = "1.2.5.20";
                src = pkgs.fetchFromGitHub {
                  owner = "p4lang";
                  repo = "p4c";
                  rev = "v${version}";
                  hash = "sha256-Whdryz1Gt0ymE7cj+mI95lW3Io9yBvLqcWa04gu5zEw=";
                  fetchSubmodules = true;
                };
                patches = oldAttrs.patches ++ [
                  (pkgs.fetchpatch {
                    name = "gcc-15.patch";
                    url = "https://raw.githubusercontent.com/geri1701/nixpkgs/e40243fbd2f0a040ee753a8a90ecd3ae6529953f/pkgs/development/compilers/p4c/gcc-15.patch";
                    hash = "sha256-RfwjE87K/xGSQc9eezVnUGlf0OrhoIk2KT0bcuN5KXE=";
                  })
                ];
                postInstall = ''
                  wrapProgram $out/bin/p4c \
                    --prefix PATH : ${
                      pkgs.lib.makeBinPath [
                        pkgs.python3
                        pkgs.stdenv.cc
                      ]
                    }
                '';
                nativeBuildInputs = oldAttrs.nativeBuildInputs ++ [
                  pkgs.makeWrapper
                ];
              });
            })
          ];
        };
      in
      {
        devShells.default = pkgs.mkShell {
          buildInputs = with pkgs; [
            python3
            ty
            ruff
            boost
            ccls
            p4c
            python3Packages.numpy
            python3Packages.pytest
          ];
        };
      }
    );
}
