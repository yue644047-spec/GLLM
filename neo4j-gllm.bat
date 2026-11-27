@ECHO OFF
rem Project 'gllm' - entry point for this project's own Neo4j instance.
rem service = neo4j
rem home    = D:\neo4j-gllm
rem ports   = bolt 7688 / http 7475
rem usage   = <this file> [status|start|stop|restart|console]     default: status
rem (keep this file ASCII-only: cmd.exe decodes .bat with the OEM code page)
call "D:\app\neo4j\neo4j-project.bat" gllm %*