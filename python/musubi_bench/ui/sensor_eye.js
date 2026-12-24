export function sensorWipes(canvases,button,invalidate) {
  let forced=false;
  button.onclick=()=>{
    forced=!forced;
    button.setAttribute('aria-pressed',String(forced));
    invalidate();
  };
  return (nodes,time,dpr)=>{
    const eyes=nodes.filter(node=>node.type==='SensorEyePip').map(node=>node.props).filter(props=>
      forced || props.occluded || Math.max(props.jello??0,Math.abs(props.streak??0)/90)>=Math.max(.001,props.wake??.7));
    if(forced&&!eyes.length) eyes.push({});
    canvases.forEach((canvas,index)=>{
      const eye=eyes[index];
      canvas.hidden=!eye;
      if(!eye) return;
      const width=Math.round(innerWidth*.27*dpr), height=Math.round(innerHeight*.25*dpr);
      if(canvas.width!==width || canvas.height!==height) {canvas.width=width;canvas.height=height;}
      const view=canvas.getContext('2d');
      view.setTransform(width/400,0,0,height/240,0,0);
      const blur=Math.min(1,Math.abs(eye.streak??0)/90), jitter=Math.min(3,Math.abs(eye.jello??0));
      const shear=row=>jitter*9*Math.sin(row*.11+time*10);
      view.fillStyle='#0f2639';view.fillRect(0,0,400,240);
      view.fillStyle='#162e2c';view.fillRect(0,108,400,132);
      view.strokeStyle='#498082';view.lineWidth=1;view.beginPath();
      for(let column=-9;column<=9;column++) {
        view.moveTo(200+column*9+shear(108),108);
        for(let row=109;row<=240;row+=2) view.lineTo(200+column*(9+(row-108)*.4)+shear(row),row);
      }
      for(const row of [108,114,124,141,168,212]) {view.moveTo(0,row);view.lineTo(400,row);}
      view.stroke();
      for(let feature=0;feature<90;feature++) {
        if((feature*37%91)/91<blur**2) continue;
        const row=feature*53%230, column=(feature*97+time*9)%400+shear(row);
        view.fillStyle=blur>.28?'#ff4155':'#51ffc1';view.fillRect(column,row,3+blur*34,3);
      }
      if(eye.occluded) {
        view.fillStyle='#090d17';view.save();view.translate(0,190+shear(190));view.rotate(-.38);
        view.fillRect(-30,-16,216,42);view.beginPath();view.arc(183,0,36,0,Math.PI*2);view.fill();view.restore();
      }
    });
  };
}
