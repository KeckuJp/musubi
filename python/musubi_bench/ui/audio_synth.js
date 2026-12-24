export function physicalSynth(button,invalidate) {
  let context, voices, enabled=false;
  button.disabled=!window.AudioContext;
  button.onclick=async()=>{
    if(!context) {
      context=new AudioContext();
      voices=['sine','sine','square','triangle'].map(type=>{
        const oscillator=context.createOscillator(), gain=context.createGain();
        oscillator.type=type;
        gain.gain.value=0;
        oscillator.connect(gain).connect(context.destination);
        oscillator.start();
        return {oscillator,gain};
      });
    }
    enabled=!enabled;
    if(enabled) await context.resume(); else await context.suspend();
    button.setAttribute('aria-pressed',String(enabled));
    invalidate();
  };
  function update(frame,divergence=0) {
    if(!enabled) return;
    const frequency=Math.min(800,Math.max(45,frame?.vib?.dom_freq_hz||90));
    const hum=Math.min(1,(frame?.vib?.rms_mps2||0)/4);
    const drift=frame?.ekf?Math.hypot(...frame.real_xyz_m.map((value,index)=>value-frame.ekf.belief_xyz_m[index])):divergence;
    const levels=[hum,hum*.55,frame?.act?.sat_pct>0 ? .35 : 0,frame?Math.min(1,drift):0];
    voices.forEach(({oscillator,gain},index)=>{
      oscillator.frequency.setTargetAtTime([frequency,2*frequency+1.5,105,330+Math.min(440,drift*90)][index],context.currentTime,.05);
      gain.gain.setTargetAtTime(frame&&!document.hidden?levels[index]*.035:0,context.currentTime,.025);
    });
  }
  document.addEventListener('visibilitychange',()=>{ if(document.hidden) update(null); });
  return update;
}
