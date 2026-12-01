' Task Scheduler entry point for "AudiobookEstateSteps".
' Runs run_estate_steps.bat with no visible console window (window style 0)
' and waits so the task's LastTaskResult stays meaningful.
' All output lands in output_files\estate_steps.log via the .bat.
Dim shell, batPath
Set shell = CreateObject("Wscript.Shell")
batPath = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName) & "\run_estate_steps.bat"
WScript.Quit shell.Run("""" & batPath & """", 0, True)
