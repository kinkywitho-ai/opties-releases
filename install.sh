#!/usr/bin/env bash
set -e
sudo pacman -S --needed python python-pyside6 gpu-screen-recorder pulseaudio-utils
mkdir -p ~/.local/share/opties
curl -L https://github.com/kinkywitho-ai/opties-releases/releases/latest/download/Opties.py -o ~/.local/share/opties/Opties.py
python ~/.local/share/opties/Opties.py
