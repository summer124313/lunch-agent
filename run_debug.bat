@echo off
chcp 65001 >nul
set PYTHONUTF8=1
set AGENT_DEBUG_UI=1
cd /d "%~dp0"
"C:/Users/Tdsheep/anaconda3/python.exe" -m streamlit run app.py
pause
