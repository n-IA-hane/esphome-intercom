// Node platform doubles around the real media worker, never another driver.
import {AudioTransportWorker} from "../../custom_components/voip_stack/frontend/voip-stack-audio-transport-worker.js";
import {BrowserAudioTransport} from "../../custom_components/voip_stack/frontend/voip-stack-audio-transport.js";

const nativeNodeSocket = globalThis.WebSocket;
const pendingSockets = [];

class Port {
  constructor() {this._onmessage=null;this.closed=false;this.peer=null;this.queue=[];this.started=false;}
  get onmessage() {return this._onmessage;}
  set onmessage(value) {this._onmessage=value;if(value)this.start();}
  start() {this.started=true;this.drain();}
  close() {this.closed=true;this._onmessage=null;this.queue=[];}
  drain() {
    if(this.closed||!this.started||!this._onmessage||!this.queue.length||this.scheduled)return;
    this.scheduled=true;
    queueMicrotask(()=>{
      this.scheduled=false;
      if(this.closed||!this.started||!this._onmessage)return;
      const data=this.queue.shift();
      this._onmessage({data});this.drain();
    });
  }
  postMessage(data, transfer=[]) {
    const peer=this.peer;
    const copied=structuredClone(data, {transfer});
    if(!peer.closed){peer.queue.push(copied);peer.drain();}
  }
}
class Channel {
  constructor() {
    this.port1=new Port();this.port2=new Port();
    this.port1.peer=this.port2;this.port2.peer=this.port1;
  }
}

export function installAudioWorkerPlatform(target=globalThis, {nativePorts=false}={}) {
  target.URL ||= URL;
  if(!nativePorts)target.MessageChannel=Channel;
  const Original=target.AudioWorkletNode;
  if(!nativePorts && Original && !Original.audioPortPlatform) {
    target.AudioWorkletNode=class extends Original {
      static audioPortPlatform=true;
      constructor(...args) {
        super(...args);
        const previous=this.port.postMessage?.bind(this.port);
        this.port.postMessage=(data,transfer)=>{
          if(data.type!=="attach_transport")return previous?.(data,transfer);
          const port=this.pcmPort=data.port;
          this.messages ||= [];
          port.onmessage=({data:message})=>{
            if(message.type==="closed") {
              port.postMessage({type:"closed"});port.close();
            } else if(message.type==="audio")this.messages.push(message);
          };
          port.start();port.postMessage({type:"ready"});
        };
      }
    };
  }
  const NativeWorker=target.Worker;
  target.Worker=class {
    constructor(url,options) {
      if(nativePorts && !new URL(String(url),target.location?.href || import.meta.url)
          .pathname.endsWith('/voip-stack-audio-transport-worker.js')) {
        return new NativeWorker(url,options);
      }
      const selected=pendingSockets.shift();
      const owner=this;
      const scope={
        WebSocket:class {
          constructor(url) {
            if(selected)return selected(url);
            if(typeof target.WebSocket!=="function" || (!nativePorts && target.WebSocket===nativeNodeSocket))
              throw new Error("Node test requires a controlled WebSocket mock");
            return new target.WebSocket(url);
          }
        },
        postMessage(data) {queueMicrotask(()=>{if(!owner.terminated)owner.onmessage?.({data});});},
        close() {owner.workerClosed=true;},
      };
      this.driver=new AudioTransportWorker(scope);
    }
    postMessage(data) {
      queueMicrotask(()=>{
        if(this.terminated)return;
        try {this.driver.command(data);}
        catch(error) {this.onerror?.({error});}
      });
    }
    terminate() {
      if(this.terminated)return;
      this.terminated=true;
      this.driver.shutdown();
    }
  };
}

export const flushAudioWorker=()=>new Promise(resolve=>{
  if(typeof setImmediate==='function')setImmediate(resolve);
  else setTimeout(resolve,0);
});
export const socketForTransport=transport=>transport?._worker?.driver?.socket;
export function emitCapture(node,buffer) {
  node.pcmPort.postMessage({type:"audio",buffer});
}
export function deliverSocket(socket,data) {socket.onmessage({data});}

export async function createAudioTransport(socket, payload, onStats=()=>{}) {
  pendingSockets.push(()=>{
    socket.send ||= ()=>{};
    const close=socket.close?.bind(socket);
    let closed=false;
    socket.close=()=>{
      if(closed)return;
      closed=true;close?.();socket.readyState=3;
      queueMicrotask(()=>socket.onclose?.());
    };
    queueMicrotask(()=>{
      socket.readyState=1;socket.onopen?.();
      socket.onmessage?.({data:JSON.stringify(payload)});
    });
    return socket;
  });
  const transport=new BrowserAudioTransport("ws://controlled-node.test",onStats);
  await new Promise((resolve,reject)=>{
    transport.onerror=reject;transport.onclose=()=>reject(new Error("Test socket closed before hello"));
    transport.onmessage=event=>{
      const message=JSON.parse(event.data);
      if(message.tx_format||message.selected_tx_format)resolve(message);
    };
  });
  transport.onclose=null;transport.onmessage=null;
  Object.defineProperty(transport,"closed",{get:()=>socket.closed});
  return transport;
}
