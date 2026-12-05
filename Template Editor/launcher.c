/* Windows x64 launcher; no embedded runtime or external downloads. */
typedef unsigned short wchar_t;
__declspec(dllimport) unsigned long __stdcall GetModuleFileNameW(void*,wchar_t*,unsigned long);
__declspec(dllimport) void __stdcall ExitProcess(unsigned int);
__declspec(dllimport) void* __stdcall ShellExecuteW(void*,const wchar_t*,const wchar_t*,const wchar_t*,const wchar_t*,int);
__declspec(dllimport) int __stdcall MessageBoxW(void*,const wchar_t*,const wchar_t*,unsigned int);
static wchar_t dir[32768];
void mainCRTStartup(void){
 unsigned long n=GetModuleFileNameW(0,dir,32768); if(!n||n>=32768){ExitProcess(1);return;}
 while(n&&dir[n-1]!=L'\\')--n; if(!n){ExitProcess(1);return;}dir[n-1]=0;
 void* status=ShellExecuteW(0,L"open",L"powershell.exe",L"-NoProfile -ExecutionPolicy Bypass -File .\\OPEN_TEMPLATE_EDITOR.ps1",dir,1);
 if((unsigned long long)status<=32){MessageBoxW(0,L"Could not start PowerShell. Run OPEN_TEMPLATE_EDITOR.ps1 from the Template Editor folder.",L"Template Editor",0x10);ExitProcess(1);}ExitProcess(0);
}
