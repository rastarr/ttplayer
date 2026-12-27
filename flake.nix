{
  description = "TT Player: listen to a TikTok channel, oldest to newest";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-26.11";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      python = pkgs.python3.withPackages (ps: [ ps.pyside6 ]);
      desktop = pkgs.makeDesktopItem {
        name = "ttplayer";
        desktopName = "TT Player";
        comment = "Listen to a TikTok channel, oldest to newest";
        exec = "ttplayer";
        icon = "multimedia-audio-player";
        categories = [ "AudioVideo" "Audio" "Player" ];
      };
    in
    {
      packages.${system}.default = pkgs.stdenv.mkDerivation {
        pname = "ttplayer";
        version = "1.0";
        src = ./.;
        nativeBuildInputs = [ pkgs.qt6.wrapQtAppsHook pkgs.makeWrapper ];
        buildInputs = [ pkgs.qt6.qtbase pkgs.qt6.qtwayland ];
        dontWrapQtApps = true;
        installPhase = ''
          install -Dm644 ttplayer.py $out/share/ttplayer/ttplayer.py
          cp -r ${desktop}/share/applications $out/share/
          # --suffix: a newer yt-dlp already on PATH wins over the bundled one.
          makeWrapper ${python}/bin/python3 $out/bin/ttplayer \
            "''${qtWrapperArgs[@]}" \
            --add-flags $out/share/ttplayer/ttplayer.py \
            --suffix PATH : ${pkgs.lib.makeBinPath [ pkgs.mpv pkgs.yt-dlp ]}
        '';
        meta.mainProgram = "ttplayer";
      };
    };
}
