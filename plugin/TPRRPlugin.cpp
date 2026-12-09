//===- TPRRPlugin.cpp - Transformation-Provenance-Based Runtime Rollback ---===//
//
// Out-of-tree LLVM 18 pass plugin for the new pass manager.
//
//   opt-18 -load-pass-plugin=./libTPRR.so -passes='default<O3>' in.ll -o out.bc
//
// What it does
//  1. Provenance tagging. PassInstrumentation callbacks run before and after
//     every tracked pass (T1 inline, T2 licm, T3 loop-vectorize, T4 loop-unroll,
//     T5 slp-vectorize). The plugin fingerprints every region (each loop and the
//     loop-free part of each function) before and after, and stamps every region
//     whose fingerprint changed with {transformation id, pass, order, params}.
//  2. Region identity. A loop region is identified by the source location of its
//     loop header ("gemm.c:84:5:loop"), so it is stable across rebuilds. Code
//     cloned by a pass (vector body + scalar remainder, inlined copies) keeps the
//     same location, so the clone inherits the union of its parents' stamps.
//  3. Stamps survive. Passes drop unknown metadata, so stamps live in the plugin
//     and are re-applied at the end of the pipeline as !tprr.prov on functions
//     and on loop latch branches (next to !llvm.loop).
//  4. Provenance map. The final region -> ordered transformations list is written
//     as JSON (TPRR_MAP_OUT); tprr_map.py adds address ranges and embeds it in a
//     .tprr section of the binary.
//  5. Selective rollback. TPRR_ROLLBACK switches one transformation off for one
//     region only, and every other transformation is replayed unchanged:
//        T4 loop-unroll     -> llvm.loop.unroll.disable on that loop nest
//        T3 loop-vectorize  -> llvm.loop.vectorize.enable = false on that nest
//        T1 inline          -> noinline on the call sites that bring the region in
//        T2 licm            -> plugin skips LICM on loops of that nest
//        T5 slp-vectorize   -> plugin skips SLP on the function holding the region
//     TPRR_DISABLE switches a transformation off everywhere (attribution variants).
//  6. Runtime probes. With TPRR_PROBES=1, calls to __tprr_enter/__tprr_exit are
//     inserted around the outermost monitored loop of each nest, after all
//     optimization, so they never change what the optimizer decides.
//
// Environment (read once when the plugin is loaded):
//   TPRR_MAP_OUT=path           write the provenance map JSON here
//   TPRR_DISABLE=T3,T4          skip these transformations everywhere
//   TPRR_ROLLBACK=T4@gemm.c:84:5:loop;T5@func:main   per-region rollback rules
//   TPRR_PROBES=1               insert runtime probes
//   TPRR_INJECT_FAULT=<region>  correctness self-test only: simulate a buggy
//                               optimization that removes every fdiv in that loop nest
//                               (faster, but wrong whenever the divisions matter)
//   TPRR_PROBE_FILTER=kernel_,region_   only probe loops whose source function
//                               starts with one of these prefixes (default: all)
//===----------------------------------------------------------------------===//

#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/ADT/StringRef.h"
#include "llvm/Analysis/CGSCCPassManager.h"
#include "llvm/Analysis/LazyCallGraph.h"
#include "llvm/Analysis/LoopInfo.h"
#include "llvm/Analysis/LoopNestAnalysis.h"
#include "llvm/IR/Constants.h"
#include "llvm/IR/DebugInfoMetadata.h"
#include "llvm/IR/Dominators.h"
#include "llvm/IR/Function.h"
#include "llvm/IR/IRBuilder.h"
#include "llvm/IR/InstrTypes.h"
#include "llvm/IR/Instructions.h"
#include "llvm/IR/IntrinsicInst.h"
#include "llvm/IR/Module.h"
#include "llvm/IR/PassInstrumentation.h"
#include "llvm/IR/PassManager.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Passes/PassPlugin.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/Support/xxhash.h"
#include "llvm/Transforms/Utils/LoopSimplify.h"

#include <algorithm>
#include <cstdlib>
#include <map>
#include <set>
#include <string>
#include <vector>

using namespace llvm;

namespace {

//===----------------------------------------------------------------------===//
// Tracked transformations
//===----------------------------------------------------------------------===//
struct TDef {
  const char *Id;
  const char *Name;
  std::vector<std::string> PassIDs;
};

const std::vector<TDef> &tdefs() {
  static const std::vector<TDef> T = {
      {"T1", "inline", {"InlinerPass"}},
      {"T2", "licm", {"LICMPass", "LNICMPass"}},
      {"T3", "loop-vectorize", {"LoopVectorizePass"}},
      {"T4", "loop-unroll", {"LoopUnrollPass", "LoopFullUnrollPass"}},
      {"T5", "slp-vectorize", {"SLPVectorizerPass"}},
  };
  return T;
}

int tidOfPass(StringRef PassID) {
  const auto &T = tdefs();
  for (unsigned i = 0; i < T.size(); ++i)
    for (const auto &P : T[i].PassIDs)
      if (PassID == P)
        return (int)i;
  return -1;
}

int tidOfId(StringRef Id) {
  const auto &T = tdefs();
  for (unsigned i = 0; i < T.size(); ++i)
    if (Id.trim() == T[i].Id)
      return (int)i;
  return -1;
}

//===----------------------------------------------------------------------===//
// Configuration
//===----------------------------------------------------------------------===//
struct Config {
  std::string MapOut;
  std::set<int> Disabled;                       // tid
  std::map<int, std::set<std::string>> Rules;   // tid -> {region | func:NAME}
  std::vector<std::string> RuleText;
  bool Probes = false;
  std::vector<std::string> ProbeFilter;         // prefixes of source function
  std::string Fault;                            // region for the injected fault
};

Config &cfg() {
  static Config C;
  return C;
}

std::vector<std::string> splitList(const char *S, char Sep) {
  std::vector<std::string> Out;
  if (!S)
    return Out;
  SmallVector<StringRef, 8> Parts;
  StringRef(S).split(Parts, Sep, -1, false);
  for (StringRef P : Parts)
    if (!P.trim().empty())
      Out.push_back(P.trim().str());
  return Out;
}

void readConfig() {
  Config &C = cfg();
  if (const char *P = std::getenv("TPRR_MAP_OUT"))
    C.MapOut = P;
  for (auto &T : splitList(std::getenv("TPRR_DISABLE"), ','))
    if (int t = tidOfId(T); t >= 0)
      C.Disabled.insert(t);
  for (auto &R : splitList(std::getenv("TPRR_ROLLBACK"), ';')) {
    auto Pos = R.find('@');
    if (Pos == std::string::npos)
      continue;
    int t = tidOfId(R.substr(0, Pos));
    if (t < 0)
      continue;
    C.Rules[t].insert(R.substr(Pos + 1));
    C.RuleText.push_back(R);
  }
  if (const char *P = std::getenv("TPRR_PROBES"))
    C.Probes = StringRef(P) == "1";
  C.ProbeFilter = splitList(std::getenv("TPRR_PROBE_FILTER"), ',');
  if (const char *P = std::getenv("TPRR_INJECT_FAULT"))
    C.Fault = P;
}

//===----------------------------------------------------------------------===//
// Region identity
//===----------------------------------------------------------------------===//
std::string locRegion(const DILocation *DL) {
  if (!DL)
    return "";
  return (sys::path::filename(DL->getFilename()) + ":" + Twine(DL->getLine()) +
          ":" + Twine(DL->getColumn()) + ":loop")
      .str();
}

// Source range of every loop whose !llvm.loop carries clang's start/end locations.
// Loops created by passes sometimes lose those locations (e.g. the remainder loop of
// runtime unrolling); such a copy is mapped onto the innermost source loop whose range
// contains its code, so it keeps its parent's region id and inherits its stamps.
struct SrcLoop {
  std::string File, Id;
  std::pair<unsigned, unsigned> Begin, End;
};
std::vector<SrcLoop> &srcLoops() {
  static std::vector<SrcLoop> V;
  return V;
}

const DILocation *loopIDStart(const Loop *L, const DILocation **End) {
  *End = nullptr;
  MDNode *ID = L->getLoopID();
  if (!ID)
    return nullptr;
  const DILocation *Start = nullptr;
  for (unsigned i = 1; i < ID->getNumOperands(); ++i)
    if (auto *DL = dyn_cast<DILocation>(ID->getOperand(i))) {
      if (!Start)
        Start = DL;
      else if (!*End)
        *End = DL;
    }
  return Start;
}

const DILocation *anyLoc(const Loop *L) {
  Loop::LocRange R = L->getLocRange(); // preheader / header terminator
  if (R.getStart())
    return R.getStart().get();
  for (BasicBlock *BB : L->blocks())
    for (Instruction &I : *BB)
      if (const DILocation *DL = I.getDebugLoc().get())
        if (DL->getLine())
          return DL;
  return nullptr;
}

std::string loopRegion(const Loop *L) {
  const DILocation *End;
  if (const DILocation *Start = loopIDStart(L, &End)) {
    std::string Id = locRegion(Start);
    std::string File = sys::path::filename(Start->getFilename()).str();
    bool Known = false;
    for (auto &S : srcLoops())
      if (S.Id == Id) {
        Known = true;
        break;
      }
    if (!Known) {
      const DILocation *E = End ? End : Start;
      srcLoops().push_back({File, Id, {Start->getLine(), Start->getColumn()},
                            {E->getLine(), End ? E->getColumn() : ~0u}});
    }
    return Id;
  }
  if (const DILocation *DL = anyLoc(L)) {
    std::string File = sys::path::filename(DL->getFilename()).str();
    std::pair<unsigned, unsigned> P{DL->getLine(), DL->getColumn()};
    const SrcLoop *Best = nullptr;
    for (auto &S : srcLoops())
      if (S.File == File && S.Begin <= P && P <= S.End &&
          (!Best || (S.Begin >= Best->Begin && S.End <= Best->End)))
        Best = &S;
    if (Best)
      return Best->Id;
    return locRegion(DL);
  }
  return "?:" + L->getHeader()->getParent()->getName().str() + ":loop";
}

std::string funcRegion(const Function &F) { return "@" + F.getName().str(); }

// Source function a loop came from (survives inlining via DILocation scope).
std::string loopOriginFunc(const Loop *L) {
  Loop::LocRange R = L->getLocRange();
  if (const DILocation *DL = R.getStart().get())
    if (DISubprogram *SP = DL->getScope()->getSubprogram())
      return SP->getName().str();
  return L->getHeader()->getParent()->getName().str();
}

// Ancestors-or-self regions of a loop (rules apply to a whole loop nest).
std::vector<std::string> nestRegions(const Loop *L) {
  std::vector<std::string> V;
  for (const Loop *P = L; P; P = P->getParentLoop())
    V.push_back(loopRegion(P));
  return V;
}

//===----------------------------------------------------------------------===//
// Region fingerprints (insensitive to value numbering elsewhere in the function)
//===----------------------------------------------------------------------===//
struct RegionFP {
  uint64_t Hash = 0;
  unsigned Instrs = 0;
  unsigned MaxVF = 0;
};
using FuncFP = std::map<std::string, RegionFP>;

std::string typeStr(Type *T) {
  std::string S;
  raw_string_ostream OS(S);
  T->print(OS);
  return OS.str();
}

// Stable = true : string-based, comparable across processes (final hash in the map,
//                 used to pool variants whose code is identical).
// Stable = false: hashes LLVM's uniqued Type*/Constant* pointers instead of printing
//                 them; only comparable inside one opt process, but ~50x cheaper. Used
//                 for the before/after diff around every tracked pass invocation.
FuncFP fingerprintFunction(const Function &CF, bool Stable = false) {
  FuncFP Out;
  if (CF.isDeclaration())
    return Out;
  Function &F = const_cast<Function &>(CF);
  DominatorTree DT(F);
  LoopInfo LI(DT);

  // Region of every block: innermost loop's region, else the function region.
  std::map<std::string, std::vector<BasicBlock *>> Blocks;
  DenseMap<const Loop *, std::string> LoopName;
  const std::string FR = funcRegion(F);
  for (BasicBlock &BB : F) {
    const Loop *L = LI.getLoopFor(&BB);
    if (!L) {
      Blocks[FR].push_back(&BB);
      continue;
    }
    auto It = LoopName.find(L);
    if (It == LoopName.end())
      It = LoopName.insert({L, loopRegion(L)}).first;
    Blocks[It->second].push_back(&BB);
  }

  for (auto &KV : Blocks) {
    DenseMap<const Value *, unsigned> Local;
    unsigned N = 0;
    for (BasicBlock *BB : KV.second) {
      Local[BB] = N++;
      for (Instruction &I : *BB)
        Local[&I] = N++;
    }
    RegionFP FP;
    if (!Stable) {
      uint64_t H = 0x51ed27;
      auto mix = [&](uint64_t V) { H = (uint64_t)hash_combine(H, V); };
      auto enc = [&](const Value *V) {
        if (auto It = Local.find(V); It != Local.end()) {
          mix(1); mix(It->second);
        } else if (auto *A = dyn_cast<Argument>(V)) {
          mix(2); mix(A->getArgNo());
        } else if (auto *I = dyn_cast<Instruction>(V)) {
          mix(3); mix(I->getOpcode());
        } else if (isa<BasicBlock>(V)) {
          mix(4);
        } else if (isa<MetadataAsValue>(V) || isa<InlineAsm>(V)) {
          mix(5);
        } else {
          mix(6); mix((uintptr_t)V);   // constants and globals are uniqued
        }
      };
      for (BasicBlock *BB : KV.second) {
        mix(0xB10C);
        for (Instruction &I : *BB) {
          if (isa<DbgInfoIntrinsic>(I))
            continue;
          ++FP.Instrs;
          if (auto *VT = dyn_cast<FixedVectorType>(I.getType()))
            FP.MaxVF = std::max<unsigned>(FP.MaxVF, VT->getNumElements());
          mix(I.getOpcode());
          mix((uintptr_t)I.getType());
          mix(I.getRawSubclassOptionalData());
          if (auto *Cmp = dyn_cast<CmpInst>(&I))
            mix(Cmp->getPredicate());
          if (auto *GEP = dyn_cast<GetElementPtrInst>(&I))
            mix((uintptr_t)GEP->getSourceElementType());
          if (auto *AI = dyn_cast<AllocaInst>(&I))
            mix((uintptr_t)AI->getAllocatedType());
          if (auto *SV = dyn_cast<ShuffleVectorInst>(&I))
            for (int M : SV->getShuffleMask())
              mix((uint64_t)(int64_t)M);
          if (auto *PN = dyn_cast<PHINode>(&I))
            for (unsigned i = 0; i < PN->getNumIncomingValues(); ++i)
              enc(PN->getIncomingBlock(i));
          for (const Use &U : I.operands())
            enc(U.get());
        }
      }
      FP.Hash = H;
      Out[KV.first] = FP;
      continue;
    }
    auto enc = [&](const Value *V, raw_string_ostream &OS) {
      if (auto It = Local.find(V); It != Local.end()) {
        OS << "L" << It->second;
      } else if (auto *A = dyn_cast<Argument>(V)) {
        OS << "A" << A->getArgNo();
      } else if (auto *I = dyn_cast<Instruction>(V)) {
        OS << "X" << I->getOpcodeName();
      } else if (isa<BasicBlock>(V)) {
        OS << "XB";
      } else if (isa<MetadataAsValue>(V) || isa<InlineAsm>(V)) {
        OS << "M";
      } else if (auto *C = dyn_cast<Constant>(V)) {
        C->printAsOperand(OS, true);
      } else {
        OS << "?";
      }
    };
    std::string S;
    raw_string_ostream OS(S);
    for (BasicBlock *BB : KV.second) {
      OS << "|B";
      for (Instruction &I : *BB) {
        if (isa<DbgInfoIntrinsic>(I))
          continue;
        ++FP.Instrs;
        if (auto *VT = dyn_cast<FixedVectorType>(I.getType()))
          FP.MaxVF = std::max<unsigned>(FP.MaxVF, VT->getNumElements());
        OS << ";" << I.getOpcodeName() << ":" << typeStr(I.getType()) << ":"
           << I.getRawSubclassOptionalData();
        if (auto *Cmp = dyn_cast<CmpInst>(&I))
          OS << ":p" << (unsigned)Cmp->getPredicate();
        if (auto *GEP = dyn_cast<GetElementPtrInst>(&I))
          OS << ":g" << typeStr(GEP->getSourceElementType());
        if (auto *AI = dyn_cast<AllocaInst>(&I))
          OS << ":a" << typeStr(AI->getAllocatedType());
        if (auto *SV = dyn_cast<ShuffleVectorInst>(&I))
          for (int M : SV->getShuffleMask())
            OS << ":m" << M;
        if (auto *PN = dyn_cast<PHINode>(&I))
          for (unsigned i = 0; i < PN->getNumIncomingValues(); ++i) {
            OS << ":in";
            enc(PN->getIncomingBlock(i), OS);
          }
        for (const Use &U : I.operands()) {
          OS << ",";
          enc(U.get(), OS);
        }
      }
    }
    OS.flush();
    FP.Hash = xxh3_64bits(StringRef(S));
    Out[KV.first] = FP;
  }
  return Out;
}

// Cheap whole-function change detector: one linear pass, no dominator tree / loop
// info. Most tracked invocations (LICM or full-unroll attempts on remainder loops)
// change nothing, so the per-region breakdown is only recomputed when this changes.
uint64_t cheapHash(const Function &F) {
  uint64_t H = 0xcbf29ce484222325ull ^ F.size();
  auto mix = [&H](uint64_t V) {
    H ^= V + 0x9e3779b97f4a7c15ull + (H << 6) + (H >> 2);
  };
  for (const BasicBlock &BB : F) {
    mix((uintptr_t)&BB);
    for (const Instruction &I : BB) {
      mix((uintptr_t)&I);
      mix(I.getOpcode() | ((uint64_t)I.getRawSubclassOptionalData() << 32));
      if (auto *Cmp = dyn_cast<CmpInst>(&I))
        mix(Cmp->getPredicate());
      if (auto *PN = dyn_cast<PHINode>(&I))
        for (const BasicBlock *B : PN->blocks())
          mix((uintptr_t)B);
      for (const Use &U : I.operands())
        mix((uintptr_t)U.get());
    }
  }
  return H;
}

// Cache of region fingerprints per function. An entry stays valid until some pass
// reports a change to that function (PreservedAnalyses not all-preserved), so the
// expensive per-region breakdown is only recomputed for functions that changed.
// TPRR_PARANOID=1 additionally validates every cache hit with cheapHash().
struct FPCacheEntry {
  bool Valid = false;
  uint64_t Cheap = 0;
  const BasicBlock *Entry = nullptr;
  size_t Blocks = 0;
  FuncFP FP;
};
DenseMap<const Function *, FPCacheEntry> &fpCache() {
  static DenseMap<const Function *, FPCacheEntry> C;
  return C;
}
bool paranoid() {
  static bool P = [] {
    const char *E = std::getenv("TPRR_PARANOID");
    return E && *E == '1';
  }();
  return P;
}

const FuncFP &regionFP(const Function &F) {
  FPCacheEntry &E = fpCache()[&F];
  const BasicBlock *Entry = F.empty() ? nullptr : &F.getEntryBlock();
  bool Ok = E.Valid && E.Entry == Entry && E.Blocks == F.size();
  if (Ok && paranoid() && cheapHash(F) != E.Cheap) {
    errs() << "tprr: paranoid check: stale fingerprint for " << F.getName() << "\n";
    Ok = false;
  }
  if (!Ok) {
    E.FP = fingerprintFunction(F);
    E.Valid = true;
    E.Entry = Entry;
    E.Blocks = F.size();
    if (paranoid())
      E.Cheap = cheapHash(F);
  }
  return E.FP;
}

void markDirty(const Function *F) {
  auto It = fpCache().find(F);
  if (It != fpCache().end())
    It->second.Valid = false;
}

void markAllDirty() {
  for (auto &KV : fpCache())
    KV.second.Valid = false;
}

//===----------------------------------------------------------------------===//
// Provenance store
//===----------------------------------------------------------------------===//
struct Stamp {
  int Tid;
  unsigned Order;     // pipeline position of the first change
  unsigned Times = 1; // how many invocations changed the region
  unsigned VF = 0;    // widest vector type seen after the pass
  unsigned InstrBefore = 0, InstrAfter = 0;
};
struct Event {
  int Tid;
  unsigned Order;
  std::string What;
};
struct RegionInfo {
  std::string Kind; // "loop" | "function"
  std::vector<Stamp> Stamps;
  std::vector<Event> Events;
};

struct Store {
  std::map<std::string, RegionInfo> Regions;
  unsigned Order = 0;
  struct Pending {
    int Tid;
    unsigned Order;
    std::vector<const Function *> Fns;
    const Module *M;
    std::map<const Function *, FuncFP> Before;
  };
  std::vector<Pending> Stack;
  std::map<std::string, unsigned> RuleHits; // rule text -> sites / skipped runs
} S;

RegionInfo &region(const std::string &R) {
  RegionInfo &RI = S.Regions[R];
  if (RI.Kind.empty())
    RI.Kind = (!R.empty() && R[0] == '@') ? "function" : "loop";
  return RI;
}

void addStamp(const std::string &R, int Tid, unsigned Order, const RegionFP &B,
              const RegionFP &A) {
  RegionInfo &RI = region(R);
  for (Stamp &St : RI.Stamps)
    if (St.Tid == Tid) {
      ++St.Times;
      St.InstrAfter = A.Instrs;
      St.VF = std::max(St.VF, A.MaxVF);
      return;
    }
  Stamp St;
  St.Tid = Tid;
  St.Order = Order;
  St.VF = A.MaxVF;
  St.InstrBefore = B.Instrs;
  St.InstrAfter = A.Instrs;
  RI.Stamps.push_back(St);
}

// Functions touched by a pass invocation on this IR unit.
std::vector<const Function *> scopeOf(Any &IR, const Module *&M) {
  std::vector<const Function *> Fns;
  M = nullptr;
  if (auto **F = llvm::any_cast<const Function *>(&IR)) {
    Fns.push_back(*F);
  } else if (auto **L = llvm::any_cast<const Loop *>(&IR)) {
    Fns.push_back((*L)->getHeader()->getParent());
  } else if (auto **C = llvm::any_cast<const LazyCallGraph::SCC *>(&IR)) {
    for (const LazyCallGraph::Node &N : **C)
      Fns.push_back(&N.getFunction());
  } else if (auto **Mod = llvm::any_cast<const Module *>(&IR)) {
    for (const Function &F : **Mod)
      Fns.push_back(&F);
  } else if (auto **LN = llvm::any_cast<const LoopNest *>(&IR)) {
    Fns.push_back((*LN)->getParent());
  }
  if (!Fns.empty())
    M = Fns.front()->getParent();
  return Fns;
}

void diffAndStamp(Store::Pending &P) {
  // Only rescan functions that still exist.
  std::set<const Function *> Alive;
  if (P.M)
    for (const Function &F : *P.M)
      Alive.insert(&F);
  std::map<std::string, RegionFP> Before, After;
  auto merge = [](std::map<std::string, RegionFP> &Dst, const FuncFP &Src,
                  const Function *F) {
    for (auto &KV : Src) {
      RegionFP &D = Dst[KV.first];
      D.Hash = hash_combine(D.Hash, xxh3_64bits(F->getName()), KV.second.Hash);
      D.Instrs += KV.second.Instrs;
      D.MaxVF = std::max(D.MaxVF, KV.second.MaxVF);
    }
  };
  for (const Function *F : P.Fns)
    markDirty(F);
  for (auto &KV : P.Before)
    merge(Before, KV.second, KV.first);
  for (const Function *F : P.Fns)
    if (Alive.count(F))
      merge(After, regionFP(*F), F);

  for (auto &KV : After) {
    auto It = Before.find(KV.first);
    if (It == Before.end() || It->second.Hash != KV.second.Hash)
      addStamp(KV.first, P.Tid, P.Order,
               It == Before.end() ? RegionFP() : It->second, KV.second);
  }
  for (auto &KV : Before)
    if (!After.count(KV.first)) {
      RegionInfo &RI = region(KV.first);
      RI.Events.push_back({P.Tid, P.Order, "removed"});
    }
}

//===----------------------------------------------------------------------===//
// Should a tracked pass run on this IR unit?  (global disable + LICM/SLP rules)
//===----------------------------------------------------------------------===//
std::string functionRuleTarget(const Function &CF, const std::set<std::string> &Rs) {
  std::string FT = "func:" + CF.getName().str();
  if (Rs.count(FT))
    return FT;
  if (CF.isDeclaration())
    return "";
  Function &F = const_cast<Function &>(CF);
  DominatorTree DT(F);
  LoopInfo LI(DT);
  for (Loop *L : LI.getLoopsInPreorder())
    if (Rs.count(loopRegion(L)))
      return loopRegion(L);
  return "";
}

bool shouldRun(StringRef PassID, Any IR) {
  int Tid = tidOfPass(PassID);
  if (Tid < 0)
    return true;
  Config &C = cfg();
  if (C.Disabled.count(Tid))
    return false;
  auto It = C.Rules.find(Tid);
  if (It == C.Rules.end())
    return true;
  const std::set<std::string> &Rs = It->second;
  std::string Id = tdefs()[Tid].Id;
  auto skip = [&](const std::string &Target) {
    ++S.RuleHits[Id + "@" + Target];
    return false;
  };
  if (Id == "T2") {
    if (auto **L = llvm::any_cast<const Loop *>(&IR)) {
      for (auto &R : nestRegions(*L))
        if (Rs.count(R))
          return skip(R);
      std::string FT = "func:" + (*L)->getHeader()->getParent()->getName().str();
      if (Rs.count(FT))
        return skip(FT);
    }
    return true;
  }
  // Function-granularity skip for function passes (SLP, and func: rules).
  if (auto **F = llvm::any_cast<const Function *>(&IR)) {
    if (Id == "T5") {
      std::string T = functionRuleTarget(**F, Rs);
      return T.empty() ? true : skip(T);
    }
    std::string FT = "func:" + (*F)->getName().str();
    if (Rs.count(FT))
      return skip(FT);
  }
  return true;
}

//===----------------------------------------------------------------------===//
// Pipeline-start pass: apply per-region rollback rules as IR hints
//===----------------------------------------------------------------------===//
void setLoopHint(Loop *L, StringRef Name, Metadata *Val) {
  LLVMContext &Ctx = L->getHeader()->getContext();
  SmallVector<Metadata *, 8> Ops;
  Ops.push_back(nullptr);
  if (MDNode *Old = L->getLoopID())
    for (unsigned i = 1; i < Old->getNumOperands(); ++i) {
      if (auto *N = dyn_cast<MDNode>(Old->getOperand(i)))
        if (N->getNumOperands())
          if (auto *S = dyn_cast<MDString>(N->getOperand(0)))
            if (S->getString() == Name)
              continue;
      Ops.push_back(Old->getOperand(i));
    }
  SmallVector<Metadata *, 2> Hint{MDString::get(Ctx, Name)};
  if (Val)
    Hint.push_back(Val);
  Ops.push_back(MDNode::get(Ctx, Hint));
  MDNode *New = MDNode::getDistinct(Ctx, Ops);
  New->replaceOperandWith(0, New);
  L->setLoopID(New);
}

struct TPRRApplyRulesPass : PassInfoMixin<TPRRApplyRulesPass> {
  PreservedAnalyses run(Module &M, ModuleAnalysisManager &MAM) {
    Config &C = cfg();
    auto &FAM = MAM.getResult<FunctionAnalysisManagerModuleProxy>(M).getManager();
    // Register the source range of every loop while clang's locations are intact.
    for (Function &F : M)
      if (!F.isDeclaration())
        for (Loop *L : FAM.getResult<LoopAnalysis>(F).getLoopsInPreorder())
          (void)loopRegion(L);
    if (C.Rules.empty())
      return PreservedAnalyses::all();
    LLVMContext &Ctx = M.getContext();
    std::map<std::string, unsigned> &Hits = S.RuleHits;
    bool Changed = false;
    for (Function &F : M) {
      if (F.isDeclaration())
        continue;
      LoopInfo &LI = FAM.getResult<LoopAnalysis>(F);
      for (Loop *L : LI.getLoopsInPreorder()) {
        std::vector<std::string> Nest = nestRegions(L);
        for (auto &KV : C.Rules) {
          StringRef Id = tdefs()[KV.first].Id;
          std::string Hit;
          for (auto &R : Nest)
            if (KV.second.count(R))
              Hit = R;
          if (Hit.empty())
            continue;
          std::string Key = (Id + "@" + Hit).str();
          if (Id == "T4") {
            setLoopHint(L, "llvm.loop.unroll.disable", nullptr);
            ++Hits[Key];
            Changed = true;
          } else if (Id == "T3") {
            setLoopHint(L, "llvm.loop.vectorize.enable",
                        ConstantAsMetadata::get(ConstantInt::getFalse(Ctx)));
            ++Hits[Key];
            Changed = true;
          } else if (Id == "T1") {
            // Call sites inside the region, and the call sites that would
            // inline the region's function into its callers.
            for (BasicBlock *BB : L->blocks())
              for (Instruction &I : *BB)
                if (auto *CB = dyn_cast<CallBase>(&I))
                  if (!isa<IntrinsicInst>(CB)) {
                    CB->addFnAttr(Attribute::NoInline);
                    ++Hits[Key];
                  }
            for (User *U : F.users())
              if (auto *CB = dyn_cast<CallBase>(U))
                if (CB->getCalledFunction() == &F &&
                    !CB->hasFnAttr(Attribute::NoInline)) {
                  CB->addFnAttr(Attribute::NoInline);
                  ++Hits[Key];
                }
            Changed = true;
          }
          // T2 / T5 are enforced later, when the pass is about to run.
        }
      }
      // func: rules for inlining -> noinline on every call site in that function
      auto T1 = C.Rules.find(tidOfId("T1"));
      if (T1 != C.Rules.end() && T1->second.count("func:" + F.getName().str()))
        for (BasicBlock &BB : F)
          for (Instruction &I : BB)
            if (auto *CB = dyn_cast<CallBase>(&I))
              if (!isa<IntrinsicInst>(CB)) {
                CB->addFnAttr(Attribute::NoInline);
                ++Hits["T1@func:" + F.getName().str()];
                Changed = true;
              }
    }
    return Changed ? PreservedAnalyses::none() : PreservedAnalyses::all();
  }
  static bool isRequired() { return true; }
};

//===----------------------------------------------------------------------===//
// Pipeline-end pass: re-apply stamps, write map, insert probes
//===----------------------------------------------------------------------===//
MDNode *stampNode(LLVMContext &Ctx, const RegionInfo &RI) {
  SmallVector<Metadata *, 8> Entries;
  auto I32 = [&](unsigned V) {
    return ConstantAsMetadata::get(ConstantInt::get(Type::getInt32Ty(Ctx), V));
  };
  for (const Stamp &St : RI.Stamps) {
    SmallVector<Metadata *, 6> E{MDString::get(Ctx, tdefs()[St.Tid].Id),
                                 MDString::get(Ctx, tdefs()[St.Tid].Name),
                                 I32(St.Order)};
    if (St.VF > 1 && (StringRef(tdefs()[St.Tid].Id) == "T3" ||
                      StringRef(tdefs()[St.Tid].Id) == "T5")) {
      E.push_back(MDString::get(Ctx, "vf"));
      E.push_back(I32(St.VF));
    }
    Entries.push_back(MDNode::get(Ctx, E));
  }
  return MDNode::get(Ctx, Entries);
}

bool probeWanted(const std::string &Origin) {
  auto &PF = cfg().ProbeFilter;
  if (PF.empty())
    return true;
  for (auto &P : PF)
    if (StringRef(Origin).starts_with(P))
      return true;
  return false;
}

struct TPRRFinalizePass : PassInfoMixin<TPRRFinalizePass> {
  PreservedAnalyses run(Module &M, ModuleAnalysisManager &MAM) {
    auto &FAM = MAM.getResult<FunctionAnalysisManagerModuleProxy>(M).getManager();
    LLVMContext &Ctx = M.getContext();

    // --- final state of every region (before probes touch the code) --------
    struct Final {
      RegionFP FP;
      std::set<std::string> Funcs;
      std::string Origin, Parent, File;
      unsigned Line = 0, Col = 0, EndLine = 0, Depth = 0, Copies = 0;
      bool Probed = false;
    };
    std::map<std::string, Final> Fin;
    for (Function &F : M) {
      if (F.isDeclaration())
        continue;
      for (auto &KV : fingerprintFunction(F, /*Stable=*/true)) {
        Final &X = Fin[KV.first];
        X.FP.Hash = hash_combine(X.FP.Hash, xxh3_64bits(F.getName()), KV.second.Hash);
        X.FP.Instrs += KV.second.Instrs;
        X.FP.MaxVF = std::max(X.FP.MaxVF, KV.second.MaxVF);
        X.Funcs.insert(F.getName().str());
      }
      LoopInfo &LI = FAM.getResult<LoopAnalysis>(F);
      for (Loop *L : LI.getLoopsInPreorder()) {
        std::string R = loopRegion(L);
        Final &X = Fin[R];
        ++X.Copies;
        X.Origin = loopOriginFunc(L);
        X.Depth = L->getLoopDepth();
        X.Parent = L->getParentLoop() ? loopRegion(L->getParentLoop()) : funcRegion(F);
        for (const SrcLoop &SL : srcLoops())
          if (SL.Id == R) {
            X.File = SL.File;
            X.Line = SL.Begin.first;
            X.Col = SL.Begin.second;
            X.EndLine = SL.End.first;
          }
        // Re-apply stamps on every latch branch of this loop.
        auto It = S.Regions.find(R);
        if (It != S.Regions.end() && !It->second.Stamps.empty()) {
          SmallVector<BasicBlock *, 4> Latches;
          L->getLoopLatches(Latches);
          MDNode *N = stampNode(Ctx, It->second);
          for (BasicBlock *BB : Latches)
            BB->getTerminator()->setMetadata("tprr.prov", N);
        }
      }
      auto It = S.Regions.find(funcRegion(F));
      if (It != S.Regions.end() && !It->second.Stamps.empty())
        F.setMetadata("tprr.prov", stampNode(Ctx, It->second));
    }

    // --- injected fault (correctness self-test only) ---------------------------
    unsigned FaultCount = 0;
    if (!cfg().Fault.empty()) {
      for (Function &F : M) {
        if (F.isDeclaration())
          continue;
        LoopInfo &LI = FAM.getResult<LoopAnalysis>(F);
        std::vector<Instruction *> Kill;
        std::set<Instruction *> Seen;
        for (Loop *L : LI.getLoopsInPreorder()) {
          std::vector<std::string> Nest = nestRegions(L);
          if (std::find(Nest.begin(), Nest.end(), cfg().Fault) == Nest.end())
            continue;
          for (BasicBlock *BB : L->blocks())
            for (Instruction &I : *BB)
              if (I.getOpcode() == Instruction::FDiv && Seen.insert(&I).second)
                Kill.push_back(&I);
        }
        for (Instruction *I : Kill) {
          I->replaceAllUsesWith(I->getOperand(0)); // "x / y" becomes "x"
          I->eraseFromParent();
          ++FaultCount;
        }
        if (!Kill.empty())
          FAM.invalidate(F, PreservedAnalyses::none());
      }
    }

    // --- probes ---------------------------------------------------------------
    bool Changed = true;
    if (cfg().Probes) {
      PointerType *Ptr = PointerType::getUnqual(Ctx);
      FunctionCallee Enter =
          M.getOrInsertFunction("__tprr_enter", Type::getVoidTy(Ctx), Ptr);
      FunctionCallee Exit =
          M.getOrInsertFunction("__tprr_exit", Type::getVoidTy(Ctx), Ptr);
      std::map<std::string, Constant *> Names;
      for (Function &F : M) {
        if (F.isDeclaration() || F.getName().starts_with("__tprr"))
          continue;
        DominatorTree &DT = FAM.getResult<DominatorTreeAnalysis>(F);
        LoopInfo &LI = FAM.getResult<LoopAnalysis>(F);
        // Outermost monitored loop of each nest.
        SmallVector<Loop *, 8> Work(LI.begin(), LI.end()), Probe;
        while (!Work.empty()) {
          Loop *L = Work.pop_back_val();
          if (probeWanted(loopOriginFunc(L)))
            Probe.push_back(L);
          else
            Work.append(L->begin(), L->end());
        }
        for (Loop *L : Probe) {
          std::string R = loopRegion(L);
          simplifyLoop(L, &DT, &LI, nullptr, nullptr, nullptr, false);
          BasicBlock *PH = L->getLoopPreheader();
          if (!PH)
            continue;
          if (!Names.count(R)) {
            IRBuilder<> B(PH->getTerminator());
            Names[R] = B.CreateGlobalStringPtr(R, "tprr.region");
          }
          IRBuilder<> B(PH->getTerminator());
          B.CreateCall(Enter, {Names[R]});
          SmallVector<BasicBlock *, 4> Exits;
          L->getUniqueExitBlocks(Exits);
          for (BasicBlock *EB : Exits) {
            IRBuilder<> BE(&*EB->getFirstInsertionPt());
            BE.CreateCall(Exit, {Names[R]});
          }
          Fin[R].Probed = true;
        }
        FAM.invalidate(F, PreservedAnalyses::none());
      }
    }

    // --- provenance map -------------------------------------------------------
    if (!cfg().MapOut.empty()) {
      json::Object Root;
      Root["module"] = sys::path::filename(M.getSourceFileName()).str();
      json::Array Ts;
      for (auto &T : tdefs()) {
        json::Array P;
        for (auto &X : T.PassIDs)
          P.push_back(X);
        Ts.push_back(json::Object{{"id", T.Id}, {"pass", T.Name}, {"llvm_passes", std::move(P)}});
      }
      Root["transforms"] = std::move(Ts);
      json::Array Dis;
      for (int t : cfg().Disabled)
        Dis.push_back(tdefs()[t].Id);
      Root["disabled"] = std::move(Dis);
      static const char *How[] = {
          "noinline on the call sites", "plugin skipped LICM on these loops",
          "llvm.loop.vectorize.enable=false on the loop nest",
          "llvm.loop.unroll.disable on the loop nest",
          "plugin skipped SLP on the function holding the region"};
      static const char *Unit[] = {"call_sites", "skipped_runs", "loops", "loops",
                                   "skipped_runs"};
      json::Array Rules;
      for (auto &R : cfg().RuleText) {
        int Tid = tidOfId(StringRef(R).split('@').first);
        auto It = S.RuleHits.find(R);
        Rules.push_back(json::Object{
            {"rule", R}, {"how", How[Tid]},
            {Unit[Tid], It == S.RuleHits.end() ? 0 : (int64_t)It->second}});
      }
      Root["rollback_rules"] = std::move(Rules);
      if (!cfg().Fault.empty())
        Root["injected_fault"] = json::Object{{"region", cfg().Fault},
                                              {"what", "every fdiv replaced by its numerator"},
                                              {"fdiv_removed", (int64_t)FaultCount}};

      std::set<std::string> All;
      for (auto &KV : S.Regions)
        All.insert(KV.first);
      for (auto &KV : Fin)
        All.insert(KV.first);
      json::Object Regs;
      for (const std::string &R : All) {
        json::Object O;
        auto FI = Fin.find(R);
        bool Present = FI != Fin.end() && FI->second.FP.Instrs > 0;
        O["kind"] = (!R.empty() && R[0] == '@') ? "function" : "loop";
        O["present"] = Present;
        if (FI != Fin.end()) {
          const Final &X = FI->second;
          json::Array Fs;
          for (auto &F : X.Funcs)
            Fs.push_back(F);
          O["funcs"] = std::move(Fs);
          O["instr_final"] = (int64_t)X.FP.Instrs;
          O["final_hash"] = llvm::utohexstr(X.FP.Hash);
          if (X.Line) {
            O["file"] = X.File;
            O["line"] = (int64_t)X.Line;
            O["col"] = (int64_t)X.Col;
            O["end_line"] = (int64_t)std::max(X.EndLine, X.Line);
          }
          if (!X.Origin.empty())
            O["origin_func"] = X.Origin;
          if (!X.Parent.empty())
            O["parent"] = X.Parent;
          if (X.Depth)
            O["depth"] = (int64_t)X.Depth;
          if (X.Copies)
            O["loop_copies"] = (int64_t)X.Copies;
          O["probed"] = X.Probed;
        }
        json::Array Tr, Ev;
        auto RI = S.Regions.find(R);
        if (RI != S.Regions.end()) {
          for (const Stamp &St : RI->second.Stamps) {
            json::Object E{{"id", tdefs()[St.Tid].Id},
                           {"pass", tdefs()[St.Tid].Name},
                           {"order", (int64_t)St.Order},
                           {"times", (int64_t)St.Times},
                           {"instr_before", (int64_t)St.InstrBefore},
                           {"instr_after", (int64_t)St.InstrAfter}};
            if (St.VF > 1)
              E["vf"] = (int64_t)St.VF;
            Tr.push_back(std::move(E));
          }
          for (const Event &E : RI->second.Events)
            Ev.push_back(json::Object{{"id", tdefs()[E.Tid].Id},
                                      {"pass", tdefs()[E.Tid].Name},
                                      {"order", (int64_t)E.Order},
                                      {"event", E.What}});
        }
        O["transforms"] = std::move(Tr);
        O["events"] = std::move(Ev);
        Regs[R] = std::move(O);
      }
      Root["regions"] = std::move(Regs);
      std::error_code EC;
      raw_fd_ostream OS(cfg().MapOut, EC, sys::fs::OF_Text);
      if (EC)
        errs() << "tprr: cannot write " << cfg().MapOut << ": " << EC.message() << "\n";
      else
        OS << formatv("{0:2}", json::Value(std::move(Root))) << "\n";
    }
    return Changed ? PreservedAnalyses::none() : PreservedAnalyses::all();
  }
  static bool isRequired() { return true; }
};

//===----------------------------------------------------------------------===//
// Registration
//===----------------------------------------------------------------------===//
void registerCallbacks(PassBuilder &PB) {
  readConfig();
  if (PassInstrumentationCallbacks *PIC = PB.getPassInstrumentationCallbacks()) {
    PIC->registerShouldRunOptionalPassCallback(
        [](StringRef P, Any IR) { return shouldRun(P, IR); });
    PIC->registerBeforeNonSkippedPassCallback([](StringRef P, Any IR) {
      int Tid = tidOfPass(P);
      if (Tid < 0)
        return;
      Store::Pending Pd;
      Pd.Tid = Tid;
      Pd.Order = ++S.Order;
      Pd.Fns = scopeOf(IR, Pd.M);
      for (const Function *F : Pd.Fns)
        Pd.Before[F] = regionFP(*F);
      S.Stack.push_back(std::move(Pd));
    });
    // Tracked pass: diff only if it reports a change (no-op invocations are free).
    // Any other pass that changes IR just marks the functions it touched dirty.
    PIC->registerAfterPassCallback([](StringRef P, Any IR, const PreservedAnalyses &PA) {
      if (tidOfPass(P) < 0) {
        if (!PA.areAllPreserved()) {
          const Module *M;
          for (const Function *F : scopeOf(IR, M))
            markDirty(F);
        }
        return;
      }
      if (S.Stack.empty())
        return;
      Store::Pending Pd = std::move(S.Stack.back());
      S.Stack.pop_back();
      if (!PA.areAllPreserved() || paranoid())
        diffAndStamp(Pd);
    });
    PIC->registerAfterPassInvalidatedCallback([](StringRef P, const PreservedAnalyses &) {
      if (tidOfPass(P) < 0) {
        markAllDirty(); // the IR unit is gone; we cannot tell which function it was in
        return;
      }
      if (S.Stack.empty())
        return;
      Store::Pending Pd = std::move(S.Stack.back());
      S.Stack.pop_back();
      diffAndStamp(Pd);
    });
  } else {
    errs() << "tprr: no PassInstrumentationCallbacks; provenance disabled\n";
  }

  PB.registerPipelineStartEPCallback(
      [](ModulePassManager &MPM, OptimizationLevel) { MPM.addPass(TPRRApplyRulesPass()); });
  PB.registerOptimizerLastEPCallback(
      [](ModulePassManager &MPM, OptimizationLevel) { MPM.addPass(TPRRFinalizePass()); });
  PB.registerPipelineParsingCallback(
      [](StringRef Name, ModulePassManager &MPM, ArrayRef<PassBuilder::PipelineElement>) {
        if (Name == "tprr-apply") {
          MPM.addPass(TPRRApplyRulesPass());
          return true;
        }
        if (Name == "tprr-finalize") {
          MPM.addPass(TPRRFinalizePass());
          return true;
        }
        return false;
      });
}

} // namespace

extern "C" LLVM_ATTRIBUTE_WEAK ::llvm::PassPluginLibraryInfo llvmGetPassPluginInfo() {
  return {LLVM_PLUGIN_API_VERSION, "TPRR", "0.2", registerCallbacks};
}
