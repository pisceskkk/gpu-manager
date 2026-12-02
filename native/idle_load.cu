// Explicitly labelled synthetic load for idle-device testing.
#include <cuda_runtime.h>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>
#include <signal.h>
#include <sys/prctl.h>
volatile sig_atomic_t stopping=0;
void stop(int){stopping=1;}
__global__ void compute(float* out){unsigned i=blockIdx.x*blockDim.x+threadIdx.x;float v=i*0.00001f;for(int k=0;k<4096;k++)v=fmaf(v,0.99999f,0.00001f);out[i]=v;}
int main(int argc,char** argv){
 sigset_t mask;sigemptyset(&mask);sigprocmask(SIG_SETMASK,&mask,nullptr);
 signal(SIGTERM,stop);signal(SIGINT,stop);
 int card=argc>1?atoi(argv[1]):0;
 int seconds=argc>2?atoi(argv[2]):1800;
 int utilization=argc>3?atoi(argv[3]):75;
 int memory=argc>4?atoi(argv[4]):80;
 const char* name=argc>5?argv[5]:"vllm-test-api";
 if(card<0||seconds<1800||seconds>7200||utilization<71||utilization>95||memory<71||memory>90
    ||strncmp(name,"vllm-test-",10)!=0||strlen(name)>15)return 1;
 prctl(PR_SET_NAME,name,0,0,0);
 if(cudaSetDevice(card)!=cudaSuccess)return 2;
 size_t free=0,total=0;
 if(cudaMemGetInfo(&free,&total)!=cudaSuccess)return 3;
 size_t amount=(size_t)(total*(memory/100.0));
 const size_t reserve=256ULL<<20;
 if(free<=reserve||amount>free-reserve||amount<4096ULL*256*sizeof(float))return 3;
 float* data=nullptr;if(cudaMalloc(&data,amount)!=cudaSuccess)return 4;
 if(cudaMemset(data,0,amount)!=cudaSuccess){cudaFree(data);return 5;}
 cudaEvent_t begin,finish;
 if(cudaEventCreate(&begin)!=cudaSuccess){cudaFree(data);return 6;}
 if(cudaEventCreate(&finish)!=cudaSuccess){cudaEventDestroy(begin);cudaFree(data);return 6;}
 using Clock=std::chrono::steady_clock;
 auto end=Clock::now()+std::chrono::seconds(seconds);
 int result=0;
 while(!stopping&&Clock::now()<end){
  auto start=Clock::now();
  // Account for GPU kernel time separately from host launch/synchronization overhead.
  double gpu_ms=0;
  auto active_end=start+std::chrono::milliseconds(100);
  do {
   if(cudaEventRecord(begin)!=cudaSuccess){result=6;break;}
   compute<<<4096,256>>>(data);
   if(cudaGetLastError()!=cudaSuccess||cudaEventRecord(finish)!=cudaSuccess||
      cudaEventSynchronize(finish)!=cudaSuccess){result=6;break;}
   float elapsed=0;
   if(cudaEventElapsedTime(&elapsed,begin,finish)!=cudaSuccess){result=6;break;}
   gpu_ms+=elapsed;
  } while(!stopping&&Clock::now()<active_end&&Clock::now()<end);
  if(result)break;
  auto period=std::chrono::duration<double,std::milli>(gpu_ms*100/utilization);
  auto wake=start+std::chrono::duration_cast<Clock::duration>(period);
  if(wake>end)wake=end;
  while(!stopping&&Clock::now()<wake){
   auto next=Clock::now()+std::chrono::milliseconds(10);
   std::this_thread::sleep_until(next<wake?next:wake);
  }
 }
 cudaEventDestroy(begin);cudaEventDestroy(finish);
 cudaFree(data);return result;
}
