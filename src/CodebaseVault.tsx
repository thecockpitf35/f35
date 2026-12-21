import React, { useState } from 'react';
import { Database, FileCode, Check, Copy, ExternalLink, ShieldCheck, Cpu } from 'lucide-react';
import codebaseData from './data/codebase_inventory.json';

interface FileInfo {
  size: number;
  lines: number;
  snippet: string;
}

export function CodebaseVault() {
  const inventory = codebaseData as Record<string, FileInfo>;
  const fileNames = Object.keys(inventory);
  const [selectedFile, setSelectedFile] = useState<string>(fileNames[0] || 'db_manager.py');
  const [copied, setCopied] = useState(false);

  const currentMeta = inventory[selectedFile] || { size: 0, lines: 0, snippet: '' };

  const handleCopy = () => {
    navigator.clipboard.writeText(currentMeta.snippet);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
        <div>
          <div className="flex items-center gap-2">
            <Database className="w-5 h-5 text-cyan-400" />
            <h3 className="text-base font-bold text-white">
              Cloned Codebase Vault & Architectural Inspector
            </h3>
          </div>
          <p className="text-xs text-slate-400 mt-1">
            Entire repository ({fileNames.length} core files, 67+ system modules) cloned and live on local disk
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span className="flex items-center gap-1.5 px-3 py-1 rounded-lg text-xs font-bold bg-emerald-950 text-emerald-400 border border-emerald-800">
            <ShieldCheck className="w-3.5 h-3.5" /> All Patches Applied
          </span>
        </div>
      </div>

      {/* Grid of File Cards with Quick Selection */}
      <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-2 text-xs">
        {fileNames.map(fname => {
          const isSelected = selectedFile === fname;
          const meta = inventory[fname];
          return (
            <button
              key={fname}
              onClick={() => setSelectedFile(fname)}
              className={`p-2.5 rounded-lg border text-left transition flex flex-col justify-between ${
                isSelected
                  ? 'bg-cyan-950/80 border-cyan-500 text-cyan-200 shadow-md shadow-cyan-900/30 ring-1 ring-cyan-500'
                  : 'bg-slate-950 border-slate-800 text-slate-300 hover:border-slate-700 hover:bg-slate-900'
              }`}
            >
              <div className="flex items-center gap-1.5 font-mono font-bold text-[11px] truncate">
                <FileCode className={`w-3.5 h-3.5 shrink-0 ${isSelected ? 'text-cyan-400' : 'text-slate-500'}`} />
                <span className="truncate">{fname}</span>
              </div>
              <div className="flex items-center justify-between text-[10px] text-slate-500 mt-2 font-mono">
                <span>{meta.lines} lines</span>
                <span>{(meta.size / 1024).toFixed(1)} KB</span>
              </div>
            </button>
          );
        })}
      </div>

      {/* Code Preview Inspector */}
      <div className="bg-slate-950 rounded-lg border border-slate-800 overflow-hidden">
        <div className="flex items-center justify-between px-4 py-2.5 bg-slate-900 border-b border-slate-800 text-xs">
          <div className="flex items-center gap-2">
            <span className="font-mono font-bold text-cyan-300">{selectedFile}</span>
            <span className="text-slate-500">•</span>
            <span className="text-slate-400">{currentMeta.lines} total lines</span>
            <span className="text-slate-500">•</span>
            <span className="text-slate-400">{(currentMeta.size / 1024).toFixed(1)} KB</span>
          </div>
          <button
            onClick={handleCopy}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 transition font-mono text-[11px]"
          >
            {copied ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
            {copied ? 'Copied' : 'Copy Snippet'}
          </button>
        </div>

        <pre className="p-4 text-xs font-mono text-slate-300 overflow-x-auto max-h-[460px] overflow-y-auto leading-relaxed bg-slate-950 selection:bg-cyan-500 selection:text-black">
          <code>{currentMeta.snippet}</code>
        </pre>
      </div>
    </div>
  );
}
