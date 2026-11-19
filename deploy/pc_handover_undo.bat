@echo off
rem Gives the PC its role back after a handover to the server (deploy\pc_handover.bat). Only after the server was stopped and its
rem state copied back to this PC. It asks for administrator rights, then asks you to type YES.
call "%~dp0pc_handover.bat" undo
