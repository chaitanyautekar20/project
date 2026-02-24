import { Line } from "react-chartjs-2";
import { useState, useEffect } from "react";

export default function CrowdChart(){
  const [data,setData]=useState([]);

  useEffect(()=>{
    const i=setInterval(()=>{
      setData(d=>[...d.slice(-20), Math.floor(Math.random()*20)]);
    },1000);
    return ()=>clearInterval(i);
  },[]);

  return <Line data={{
    labels:data.map((_,i)=>i),
    datasets:[{label:"People Count", data}]
  }}/>;
}